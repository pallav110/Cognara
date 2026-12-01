"""Tests for the deterministic requirement-slot builder.

Library only — does not import grounding_node.
"""
from nlsql.commitment.slots import (
    build_plan_constraints,
    build_requirement_slots,
    infer_aggregation_operator,
    parse_filter_column,
    parse_filter_rhs,
)
from nlsql.commitment.types import stable_short_hash


def _ids(result) -> set[str]:
    return {s.slot_id for s in result.slots}


def _by_id(result):
    return {s.slot_id: s for s in result.slots}


class TestExampleATotalJobs:
    def test_entity_jobs_and_metric_count(self):
        result = build_requirement_slots({
            "metric": "total jobs",
            "key_entities": ["jobs"],
            "dimensions": [],
            "filters": [],
            "time_range": "",
        })
        assert _ids(result) == {"entity:jobs", "metric:count"}
        assert result.hard_precommit_names == []
        metric = _by_id(result)["metric:count"]
        assert metric.hardness == "hard"
        assert metric.value == "total jobs"

    def test_entity_count_word_order_normalizes_to_count(self):
        result = build_requirement_slots({
            "metric": "proposals count",
            "key_entities": ["proposals"],
            "dimensions": ["month"],
            "time_range": "last 5 years",
        })
        assert "metric:count" in _ids(result)
        assert "metric:proposals_count" not in _ids(result)
        assert _by_id(result)["metric:count"].value == "proposals count"

    def test_total_open_proposals_strips_filter_adjective_to_count(self):
        result = build_requirement_slots({
            "metric": "total open proposals",
            "key_entities": ["proposals"],
            "filters": ["proposal_status = open"],
            "time_range": "today",
        })
        assert "metric:count" in _ids(result)
        assert "metric:total_open_proposals" not in _ids(result)
        assert _by_id(result)["metric:count"].value == "total open proposals"


class TestExampleBMonthlySalesAllTime:
    def test_dimension_month_no_time_slot(self):
        result = build_requirement_slots({
            "metric": "count",
            "key_entities": ["sales"],
            "dimensions": ["month"],
            "filters": [],
            "time_range": "all time",
        })
        assert _ids(result) == {"entity:sales", "metric:count", "dimension:month"}
        assert not any(s.slot_type == "time" for s in result.slots)


class TestExampleCFollowUpDropsProduct:
    def test_ranking_has_product_dimension(self):
        ranking = build_requirement_slots({
            "metric": "count",
            "key_entities": ["sales"],
            "dimensions": ["product"],
            "output_preference": "ranking",
        })
        assert "dimension:product" in _ids(ranking)
        assert "dimension:month" not in _ids(ranking)

    def test_trend_follow_up_rebuilds_without_product(self):
        trend = build_requirement_slots({
            "metric": "count",
            "key_entities": ["sales"],
            "dimensions": ["month"],
            "time_range": "all time",
            "output_preference": "trend",
        })
        ids = _ids(trend)
        assert "dimension:product" not in ids
        assert "dimension:month" in ids
        assert "entity:sales" in ids


class TestExampleDMandatoryJoinFilter:
    def test_adds_filter_with_join_table(self):
        sql = "groups.status = 'active'"
        result = build_requirement_slots(
            {"metric": "count", "key_entities": ["proposals"]},
            mandatory_filters=[{
                "sql_fragment": sql,
                "description": "only active groups",
                "primary_table": "proposals",
                "filter_table": "groups",
                "requires_join": True,
                "join_table": "groups",
                "join_condition": "proposals.group_fk = groups.group_id",
            }],
        )
        filt = _by_id(result)[f"filter:proposals:{stable_short_hash(sql)}"]
        assert filt.requires_join is True
        assert filt.join_table == "groups"
        assert filt.join_condition == "proposals.group_fk = groups.group_id"
        assert filt.sql_fragment == sql
        assert filt.table_hint == "proposals"
        assert filt.column_hint == "status"
        assert filt.source == "mandatory_filter"
        assert "entity:proposals" in _ids(result)


class TestHints:
    def test_table_hints_are_precommits_not_slots(self):
        result = build_requirement_slots(
            {"metric": "count", "key_entities": ["jobs"]},
            hints={"table_hints": ["oim_jobs"]},
        )
        assert result.hard_precommit_names == ["oim_jobs"]
        assert not any("oim_jobs" in s.slot_id for s in result.slots)
        assert _ids(result) == {"entity:jobs", "metric:count"}

    def test_column_hints_are_soft(self):
        result = build_requirement_slots(
            {"key_entities": ["orders"]},
            hints={"column_hints": ["order_id", "amount", "created_date", "region"]},
        )
        by_norm = {s.normalized: s for s in result.slots if s.source == "hint"}
        assert by_norm["order_id"].hardness == "soft"
        assert by_norm["order_id"].slot_type == "dimension"
        assert by_norm["amount"].hardness == "soft"
        assert by_norm["amount"].slot_type == "metric"
        assert by_norm["created_date"].slot_type == "time"
        assert by_norm["region"].slot_type == "dimension"
        assert by_norm["region"].hardness == "soft"

    def test_filter_hints_are_hard_and_parse_column(self):
        result = build_requirement_slots(
            {"key_entities": ["orders"]},
            hints={"filter_hints": ["status = open"]},
        )
        filt = _by_id(result)["filter:status"]
        assert filt.hardness == "hard"
        assert filt.column_hint == "status"
        assert filt.source == "hint"
        assert filt.value == "status = open"


class TestMandatorySameTable:
    def test_same_table_fragment_does_not_set_join(self):
        sql = "parent_id IS NULL"
        result = build_requirement_slots(
            {"key_entities": ["proposals"]},
            mandatory_filters=[{
                "sql_fragment": sql,
                "primary_table": "proposals",
                "requires_join": False,
                "join_table": "",
                "join_condition": "",
            }],
        )
        filt = _by_id(result)[f"filter:proposals:{stable_short_hash(sql)}"]
        assert filt.requires_join is False
        assert filt.join_table is None
        assert filt.table_hint == "proposals"
        assert filt.column_hint == "parent_id"
        assert filt.sql_fragment == sql


class TestGlossary:
    def test_schema_linked_precommit_does_not_duplicate_entity(self):
        result = build_requirement_slots(
            {"metric": "count", "key_entities": ["jobs"]},
            glossary_hits=[{
                "term": "jobs",
                "schema_linked": True,
                "related_table": "oim_jobs",
            }],
        )
        assert result.hard_precommit_names == ["oim_jobs"]
        assert [s.slot_id for s in result.slots if s.slot_type == "entity"] == ["entity:jobs"]

    def test_new_glossary_concept_adds_entity_slot(self):
        result = build_requirement_slots(
            {"key_entities": ["customers"]},
            glossary_hits=[{
                "term": "MRR",
                "schema_linked": True,
                "related_table": "subscriptions",
            }],
        )
        assert "subscriptions" in result.hard_precommit_names
        mrr = _by_id(result)["entity:mrr"]
        assert mrr.source == "glossary"
        assert mrr.table_hint == "subscriptions"

    def test_unlinked_glossary_is_not_a_precommit(self):
        result = build_requirement_slots(
            {"key_entities": ["orders"]},
            glossary_hits=[{
                "term": "MRR",
                "schema_linked": False,
                "mentioned_table_hint": "revenue_facts",
            }],
        )
        assert result.hard_precommit_names == []
        assert "entity:mrr" not in _ids(result)


class TestPlanConstraints:
    def test_output_preference_is_not_a_slot(self):
        intent = {
            "metric": "count",
            "key_entities": ["jobs"],
            "dimensions": [],
            "output_preference": "ranking",
            "comparison_intent": "vs last month",
            "complexity": "simple",
            "user_goal": "monitor volume",
            "query_shape": "new_data",
        }
        result = build_requirement_slots(intent)
        assert "ranking" not in {s.normalized for s in result.slots}
        assert not any(s.slot_type == "dimension" and s.normalized == "ranking" for s in result.slots)
        pc = build_plan_constraints(intent)
        assert pc == {
            "output_preference": "ranking",
            "comparison_intent": "vs last month",
            "query_shape": "new_data",
            "complexity": "simple",
            "user_goal": "monitor volume",
        }


class TestTimeRange:
    def test_real_window_creates_time_slot(self):
        result = build_requirement_slots({
            "key_entities": ["orders"],
            "dimensions": ["month"],
            "time_range": "last 30 days",
        })
        assert "time:last_30_days" in _ids(result)
        assert "dimension:month" in _ids(result)

    def test_empty_time_range_no_time_slot(self):
        result = build_requirement_slots({
            "key_entities": ["orders"],
            "time_range": "",
        })
        assert not any(s.slot_type == "time" for s in result.slots)


class TestAttributeKeyEntitiesAreNotTables:
    def test_delivery_date_phrases_are_not_entity_slots(self):
        result = build_requirement_slots({
            "metric": "count of orders delivered after the estimated delivery date",
            "key_entities": [
                "orders",
                "delivery dates",
                "estimated delivery date",
            ],
        })
        assert "entity:orders" in _ids(result)
        assert "metric:count" in _ids(result)
        assert [s.slot_id for s in result.slots if s.slot_type == "metric"] == [
            "metric:count"
        ]
        assert "entity:delivery_dates" not in _ids(result)
        assert "entity:estimated_delivery_date" not in _ids(result)

    def test_keeps_attribute_phrase_when_it_is_the_only_entity(self):
        result = build_requirement_slots({
            "key_entities": ["delivery dates", "estimated delivery date"],
        })
        assert "entity:delivery_dates" in _ids(result)
        assert "entity:estimated_delivery_date" in _ids(result)


class TestFilterColumnParse:
    def test_matches_grounding_pattern(self):
        assert parse_filter_column("status = open") == "status"
        assert parse_filter_column("parent_id IS NULL") == "parent_id"
        assert parse_filter_column("created_at > 2024-01-01") == "created_at"
        assert parse_filter_column("groups.status = 'active'") == "status"
        assert parse_filter_column("not a filter") is None
        assert parse_filter_rhs("proposal_status = open") == "open"
        assert parse_filter_rhs("status = 'active'") == "active"
        assert parse_filter_rhs("parent_id IS NULL") == "NULL"


class TestInferAggregationOperator:
    def test_total_customers_is_count_not_sum(self):
        from nlsql.commitment.slots import infer_aggregation_operator

        assert infer_aggregation_operator({
            "metric": "total number of customers",
            "key_entities": ["customers"],
        }) == "count"

    def test_total_revenue_is_sum(self):
        from nlsql.commitment.slots import infer_aggregation_operator

        assert infer_aggregation_operator({
            "metric": "total revenue",
            "key_entities": ["revenue"],
        }) == "sum"


class TestTotalMeasureIsNotCount:
    def test_total_revenue_is_measure_not_count(self):
        result = build_requirement_slots({
            "metric": "total revenue",
            "key_entities": ["revenue"],
        })
        assert _ids(result) == {"metric:revenue"}
        assert _by_id(result)["metric:revenue"].value == "total revenue"
        assert "metric:count" not in _ids(result)
        assert "entity:revenue" not in _ids(result)

    def test_total_sales_is_measure_not_count_of_sales(self):
        result = build_requirement_slots({
            "metric": "total sales",
            "key_entities": ["sales"],
        })
        assert _ids(result) == {"metric:sales"}
        assert "metric:count" not in _ids(result)
        assert "entity:sales" not in _ids(result)

    def test_total_jobs_stays_count(self):
        result = build_requirement_slots({
            "metric": "total jobs",
            "key_entities": ["jobs"],
        })
        assert _ids(result) == {"entity:jobs", "metric:count"}

    def test_filter_value_does_not_create_entity_slot(self):
        result = build_requirement_slots({
            "metric": "count of jobs ready for invoicing",
            "key_entities": ["jobs", "invoicing"],
            "filters": ["job_status = ready_for_invoicing"],
        })
        assert _ids(result) == {
            "entity:jobs",
            "metric:count",
            "filter:job_status",
        }
        assert "entity:invoicing" not in _ids(result)


class TestCompoundMetric:
    def test_splits_and_drops_duplicate_measure_entity(self):
        result = build_requirement_slots({
            "metric": "revenue and average review score",
            "key_entities": [
                "products", "order_items", "order_reviews",
                "revenue", "customer ratings",
            ],
            "dimensions": ["product category"],
        })
        assert _ids(result) == {
            "metric:revenue",
            "metric:average_review_score",
            "entity:products",
            "entity:order_items",
            "entity:order_reviews",
            "entity:customer_ratings",
            "dimension:product_category",
        }
        assert "entity:revenue" not in _ids(result)
        assert _by_id(result)["metric:revenue"].value == "revenue"
        assert _by_id(result)["metric:average_review_score"].value == (
            "average review score"
        )

    def test_splits_revenue_but_poor_ratings(self):
        result = build_requirement_slots({
            "metric": "revenue but poor ratings",
        })
        values = [s.value for s in result.slots if s.slot_type == "metric"]
        assert values == ["revenue", "poor ratings"]
        assert _ids(result) >= {"metric:revenue", "metric:poor_ratings"}


class TestDimensionOwnership:
    def test_geography_dimension_uses_single_named_entity(self):
        result = build_requirement_slots({
            "metric": "revenue",
            "key_entities": ["customers"],
            "dimensions": ["city"],
        })
        assert _by_id(result)["dimension:city"].owner_entity == "customers"

    def test_explicit_entity_qualifier_wins(self):
        result = build_requirement_slots({
            "metric": "revenue",
            "key_entities": ["customers", "sellers"],
            "dimensions": ["customer city"],
        })
        assert _by_id(result)["dimension:customer_city"].owner_entity == "customers"

    def test_time_grain_is_not_entity_owned(self):
        result = build_requirement_slots({
            "metric": "revenue",
            "key_entities": ["customers"],
            "dimensions": ["month"],
        })
        assert _by_id(result)["dimension:month"].owner_entity is None


class TestDisplayRequirement:
    def test_explicit_english_label_creates_hard_display_slot(self):
        result = build_requirement_slots({
            "metric": "revenue",
            "key_entities": ["products"],
            "dimensions": ["English product category"],
            "intent_summary": "Show revenue by English product category name",
        })
        display = _by_id(result)["display:product_category"]
        assert display.hardness == "hard"

    def test_normal_category_does_not_force_translation(self):
        result = build_requirement_slots({
            "metric": "revenue",
            "key_entities": ["products"],
            "dimensions": ["product category"],
        })
        assert not any(slot.slot_type == "display" for slot in result.slots)


class TestEmbeddedCountEntity:
    def test_total_orders_without_key_entities(self):
        result = build_requirement_slots({
            "metric": "total orders",
            "key_entities": [],
        })
        assert _ids(result) == {"entity:orders", "metric:count"}
        assert _by_id(result)["metric:count"].normalized == "count"

    def test_number_of_orders_without_key_entities(self):
        result = build_requirement_slots({
            "metric": "number of orders",
            "key_entities": [],
        })
        assert "entity:orders" in _ids(result)
        assert _by_id(result)["metric:count"].normalized == "count"

    def test_total_order_spending_is_sum_not_count(self):
        result = build_requirement_slots({
            "metric": "total order spending",
            "key_entities": ["customers", "orders", "shipments"],
        })
        assert "metric:count" not in _ids(result)
        assert "entity:order_spending" not in _ids(result)
        metric = next(s for s in result.slots if s.slot_type == "metric")
        assert metric.normalized == "spending"
        assert infer_aggregation_operator({
            "metric": "total order spending",
            "key_entities": ["customers", "orders", "shipments"],
        }) == "sum"
