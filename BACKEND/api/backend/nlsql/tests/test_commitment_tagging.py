"""Tests for candidate construction and deterministic slot-coverage tagging.

Library only — does not import grounding_node. No lite-LLM advisory.
"""
from nlsql.commitment.candidates import build_candidates, is_hard_precommit
from nlsql.commitment.slots import build_requirement_slots
from nlsql.commitment.tagging import cover_strength, tag_candidates
from nlsql.commitment.types import ColumnHit


def _slots(intent, **kwargs):
    return build_requirement_slots(intent, **kwargs).slots


def _by_table(cands):
    return {c.table: c for c in cands}


def _cover(cands, table):
    return set(_by_table(cands)[table].slots_coverable)


# ── build_candidates ──────────────────────────────────────────────────────────


class TestBuildCandidates:
    def test_preserves_kb_payload_and_column_hits(self):
        fks = [{"column": "customer_id", "ref_table": "customers", "ref_column": "id"}]
        cands = build_candidates([{
            "table": "oim_jobs",
            "rrf_score": 0.42,
            "likelihood": 0.9,
            "arm_hits": ["table_phrase"],
            "phrase_rank": 1,
            "qdrant_scores": {"table_phrase": 0.81},
            "business_purpose": "Stores field service jobs",
            "table_type": "transactional",
            "has_time_columns": True,
            "has_status_column": True,
            "primary_key": ["job_id"],
            "foreign_keys": fks,
            "column_hits": [
                {"column": "job_id", "role": "identifier", "is_primary": True},
            ],
        }])
        assert len(cands) == 1
        c = cands[0]
        assert c.table == "oim_jobs"
        assert c.rrf_score == 0.42
        assert c.likelihood == 0.9
        assert c.arm_hits == ["table_phrase"]
        assert c.phrase_rank == 1
        assert c.qdrant_scores == {"table_phrase": 0.81}
        assert c.business_purpose == "Stores field service jobs"
        assert c.table_type == "transactional"
        assert c.has_time_columns is True
        assert c.has_status_column is True
        assert c.primary_key == ["job_id"]
        assert c.foreign_keys == fks
        assert c.column_hits[0].column == "job_id"
        assert c.origins == ["retrieval"]
        assert c.status == "candidate"

    def test_origin_overlay_and_extra_tables(self):
        cands = build_candidates(
            [{"table": "oim_jobs", "rrf_score": 0.4, "business_purpose": "jobs"}],
            origins={
                "oim_jobs": ["retrieval", "glossary"],
                "products": ["prior_entity"],
            },
        )
        by_t = _by_table(cands)
        assert by_t["oim_jobs"].origins == ["retrieval", "glossary"]
        assert by_t["products"].origins == ["prior_entity"]
        assert by_t["products"].rrf_score == 0.0

    def test_prior_entity_origin_is_not_hard(self):
        cands = build_candidates([{
            "table": "products",
            "rrf_score": 0.3,
            "origins": ["prior_entity"],
        }])
        assert cands[0].origins == ["prior_entity"]
        assert is_hard_precommit(cands[0]) is False

    def test_feedback_sql_is_not_hard_unless_table_hint(self):
        soft = build_candidates(
            extra_tables=[{"table": "orders", "origins": ["feedback_sql"]}],
        )
        assert is_hard_precommit(soft[0]) is False

        mixed = build_candidates(
            extra_tables=[{
                "table": "orders",
                "origins": ["feedback_sql", "table_hint"],
            }],
        )
        assert is_hard_precommit(mixed[0]) is True

    def test_query_token_and_table_hint_are_hard(self):
        cands = build_candidates(extra_tables=[
            {"table": "oim_jobs", "origins": ["query_token"]},
            {"table": "orders", "origins": ["table_hint"]},
        ])
        by_t = _by_table(cands)
        assert is_hard_precommit(by_t["oim_jobs"]) is True
        assert is_hard_precommit(by_t["orders"]) is True

    def test_try_order_follows_rrf_then_likelihood(self):
        cands = build_candidates([
            {"table": "products", "rrf_score": 0.1, "likelihood": 0.9},
            {"table": "orders", "rrf_score": 0.5, "likelihood": 0.2},
            {"table": "order_items", "rrf_score": 0.5, "likelihood": 0.8},
        ])
        assert [c.table for c in cands] == ["order_items", "orders", "products"]


# ── entity coverage ───────────────────────────────────────────────────────────


class TestEntityCoverage:
    def test_business_purpose_covers_jobs_not_raw_table_equality(self):
        slots = _slots({"metric": "total jobs", "key_entities": ["jobs"]})
        cands = tag_candidates(slots, build_candidates([
            {
                "table": "oim_jobs",
                "rrf_score": 0.8,
                "business_purpose": "Stores field service jobs",
            },
            {
                "table": "orders",
                "rrf_score": 0.4,
                "business_purpose": "Customer purchase orders",
            },
        ]))
        assert "entity:jobs" in _cover(cands, "oim_jobs")
        assert "business_purpose" in _by_table(cands)["oim_jobs"].cover_evidence["entity:jobs"]
        assert "entity:jobs" not in _cover(cands, "orders")

    def test_table_name_fold_covers_without_purpose_or_name_equality(self):
        slots = _slots({"key_entities": ["jobs"]})
        cands = tag_candidates(slots, build_candidates([{
            "table": "oim_jobs",
            "rrf_score": 0.5,
            "business_purpose": "",
        }]))
        assert "entity:jobs" in _cover(cands, "oim_jobs")
        assert "table_name" in _by_table(cands)["oim_jobs"].cover_evidence["entity:jobs"]

    def test_raw_key_entities_equal_table_is_not_the_rule(self):
        """A live table named exactly like another concept does not steal this entity."""
        slots = _slots({"key_entities": ["jobs"]})
        cands = tag_candidates(slots, build_candidates([{
            "table": "jobs",
            "rrf_score": 0.9,
            "business_purpose": "",
        }, {
            "table": "orders",
            "rrf_score": 0.8,
            "business_purpose": "",
        }]))
        # fold of table name "jobs" onto concept "jobs" is allowed (evidence: table_name)
        assert _by_table(cands)["jobs"].cover_evidence["entity:jobs"] == ["table_name"]
        assert "entity:jobs" not in _cover(cands, "orders")


# ── COUNT metric ──────────────────────────────────────────────────────────────


class TestCountMetric:
    def test_count_covered_by_entity_table_with_no_metric_column(self):
        slots = _slots({"metric": "total jobs", "key_entities": ["jobs"]})
        cands = tag_candidates(slots, build_candidates([{
            "table": "oim_jobs",
            "rrf_score": 0.7,
            "business_purpose": "Stores jobs",
            "column_hits": [
                {"column": "job_id", "role": "identifier", "is_primary": True},
            ],
        }]))
        covered = _cover(cands, "oim_jobs")
        assert covered == {"entity:jobs", "metric:count"}
        assert "count_star" in _by_table(cands)["oim_jobs"].cover_evidence["metric:count"]

    def test_count_star_same_as_count(self):
        slots = _slots({"metric": "COUNT(*)", "key_entities": ["jobs"]})
        cands = tag_candidates(slots, build_candidates([{
            "table": "oim_jobs",
            "rrf_score": 0.7,
            "business_purpose": "Stores jobs",
        }]))
        assert "metric:count" in _cover(cands, "oim_jobs")

    def test_non_entity_table_does_not_cover_count(self):
        slots = _slots({"metric": "count", "key_entities": ["jobs"]})
        cands = tag_candidates(slots, build_candidates([{
            "table": "products",
            "rrf_score": 0.6,
            "business_purpose": "Product catalog",
        }]))
        assert "metric:count" not in _cover(cands, "products")
        assert "entity:jobs" not in _cover(cands, "products")

    def test_entity_count_phrase_covered_as_count_star(self):
        slots = _slots({
            "metric": "proposals count",
            "key_entities": ["proposals"],
        })
        cands = tag_candidates(slots, build_candidates([{
            "table": "proposals",
            "rrf_score": 0.9,
            "business_purpose": "Stores proposals",
            "column_hits": [
                {"column": "proposal_id", "role": "regular"},
            ],
        }]))
        assert "metric:count" in _cover(cands, "proposals")
        assert "count_star" in _by_table(cands)["proposals"].cover_evidence["metric:count"]

    def test_total_open_proposals_covered_as_count_star(self):
        slots = _slots({
            "metric": "total open proposals",
            "key_entities": ["proposals"],
            "filters": ["proposal_status = open"],
            "time_range": "today",
        })
        cands = tag_candidates(slots, build_candidates([{
            "table": "proposals",
            "rrf_score": 0.9,
            "business_purpose": "sales proposals",
            "column_hits": [
                {"column": "status", "role": "regular", "datatype": "ENUM"},
                {"column": "created_at", "role": "regular", "datatype": "TIMESTAMP"},
            ],
        }]))
        covered = _cover(cands, "proposals")
        assert "metric:count" in covered
        assert "entity:proposals" in covered
        assert "count_star" in _by_table(cands)["proposals"].cover_evidence["metric:count"]


class TestUnitsSoldMetric:
    _ITEMS_PURPOSE = (
        "Order items records the individual products included in each order. "
        "This is a transactional line-item table."
    )
    _PRODUCT_PURPOSE = (
        "Products represents the product master data, describing each item sold "
        "along with category."
    )

    def test_line_item_table_covers_units_sold_with_count_star(self):
        slots = _slots({
            "metric": "units sold",
            "key_entities": ["products", "order_items"],
            "dimensions": ["product"],
        })
        cands = tag_candidates(slots, build_candidates([
            {
                "table": "order_items",
                "rrf_score": 0.09,
                "business_purpose": self._ITEMS_PURPOSE,
                "column_hits": [
                    {"column": "product_id"},
                    {"column": "price"},
                    {"column": "order_item_id"},
                ],
            },
            {
                "table": "products",
                "rrf_score": 0.09,
                "business_purpose": self._PRODUCT_PURPOSE,
                "column_hits": [
                    {"column": "product_id"},
                    {"column": "product_category_name"},
                ],
            },
            {
                "table": "orders",
                "rrf_score": 0.07,
                "business_purpose": "sales orders, order header",
                "column_hits": [{"column": "order_id"}],
            },
        ]))
        assert "metric:units_sold" in {s.slot_id for s in slots}
        assert "metric:units_sold" in _cover(cands, "order_items")
        assert "count_star" in _by_table(cands)["order_items"].cover_evidence[
            "metric:units_sold"
        ]
        assert "metric:units_sold" not in _cover(cands, "products")
        assert "metric:units_sold" not in _cover(cands, "orders")

    def test_quantity_column_covers_units_sold(self):
        slots = _slots({
            "metric": "units sold",
            "key_entities": ["products"],
            "dimensions": ["product"],
        })
        cands = tag_candidates(slots, build_candidates([{
            "table": "order_items",
            "rrf_score": 0.9,
            "business_purpose": "Sales line items",
            "column_hits": [
                {"column": "quantity", "role": "metric", "aggregation": "SUM"},
                {"column": "product_id"},
            ],
        }]))
        assert "metric:units_sold" in _cover(cands, "order_items")
        assert "column_name" in _by_table(cands)["order_items"].cover_evidence[
            "metric:units_sold"
        ]


# ── time dimension ────────────────────────────────────────────────────────────


class TestTimeDimension:
    def test_month_needs_temporal_role_or_has_time_columns(self):
        slots = _slots({
            "metric": "count",
            "key_entities": ["sales"],
            "dimensions": ["month"],
            "time_range": "all time",
        })
        cands = tag_candidates(slots, build_candidates([
            {
                "table": "order_items",
                "rrf_score": 0.9,
                "business_purpose": "Sales line items",
                "has_time_columns": False,
                "column_hits": [
                    {"column": "quantity", "role": "metric", "aggregation": "SUM"},
                ],
            },
            {
                "table": "orders",
                "rrf_score": 0.5,
                "business_purpose": "",
                "has_time_columns": False,
                "column_hits": [
                    {"column": "order_date", "role": "temporal", "datatype": "datetime"},
                ],
            },
            {
                "table": "products",
                "rrf_score": 0.2,
                "business_purpose": "",
                "has_time_columns": False,
                "column_hits": [
                    {"column": "month", "role": "regular"},
                ],
            },
        ]))
        assert "dimension:month" in _cover(cands, "orders")
        assert "column_role:temporal" in _by_table(cands)["orders"].cover_evidence["dimension:month"]
        assert "dimension:month" not in _cover(cands, "products")
        assert "dimension:month" not in _cover(cands, "order_items")

    def test_timestamp_datatype_covers_month_without_temporal_role(self):
        # Maven-shaped KB: created_at is TIMESTAMP but role stays "regular".
        slots = _slots({
            "metric": "count",
            "key_entities": ["proposals"],
            "dimensions": ["month"],
            "time_range": "last 5 years",
        })
        cands = tag_candidates(slots, build_candidates([{
            "table": "proposals",
            "rrf_score": 0.9,
            "business_purpose": "Stores proposals",
            "has_time_columns": False,
            "column_hits": [
                {"column": "created_at", "role": "regular", "datatype": "TIMESTAMP"},
                {"column": "event_date", "role": "regular", "datatype": "DATE"},
            ],
        }]))
        cover = _cover(cands, "proposals")
        assert "dimension:month" in cover
        assert "time:last_5_years" in cover
        evidence = _by_table(cands)["proposals"].cover_evidence
        assert "column_datatype:temporal" in evidence["dimension:month"]
        assert "column_datatype:temporal" in evidence["time:last_5_years"]

    def test_has_time_columns_covers_month_without_named_month_column(self):
        slots = _slots({
            "key_entities": ["sales"],
            "dimensions": ["month"],
        })
        cands = tag_candidates(slots, build_candidates([{
            "table": "orders",
            "rrf_score": 0.5,
            "has_time_columns": True,
            "column_hits": [],
        }]))
        assert "dimension:month" in _cover(cands, "orders")
        assert "has_time_columns" in _by_table(cands)["orders"].cover_evidence["dimension:month"]


# ── filter ────────────────────────────────────────────────────────────────────


class TestFilterCoverage:
    def test_lhs_column_covers(self):
        slots = _slots({
            "key_entities": ["orders"],
            "filters": ["status = open"],
        })
        cands = tag_candidates(slots, build_candidates([{
            "table": "orders",
            "rrf_score": 0.6,
            "business_purpose": "Customer orders",
            "column_hits": [{"column": "status", "role": "regular"}],
        }]))
        assert "filter:status" in _cover(cands, "orders")
        assert "lhs_column" in _by_table(cands)["orders"].cover_evidence["filter:status"]

    def test_table_hint_covers_without_column_hit(self):
        slots = _slots(
            {"key_entities": ["proposals"]},
            mandatory_filters=[{
                "sql_fragment": "groups.status = 'active'",
                "primary_table": "proposals",
                "requires_join": True,
                "join_table": "groups",
                "join_condition": "proposals.group_fk = groups.group_id",
            }],
        )
        cands = tag_candidates(slots, build_candidates([
            {"table": "proposals", "rrf_score": 0.8, "business_purpose": "Grant proposals"},
            {"table": "groups", "rrf_score": 0.1, "origins": ["mandatory_join"]},
        ]))
        filt_ids = [s.slot_id for s in slots if s.slot_type == "filter"]
        assert len(filt_ids) == 1
        filt_id = filt_ids[0]
        assert filt_id in _cover(cands, "proposals")
        assert "table_hint" in _by_table(cands)["proposals"].cover_evidence[filt_id]
        assert filt_id in _cover(cands, "groups")
        assert "join_table" in _by_table(cands)["groups"].cover_evidence[filt_id]


# ── lazy get_columns ──────────────────────────────────────────────────────────


class TestLazyGetColumns:
    def test_called_only_for_next_try_order_table(self):
        slots = _slots({
            "metric": "total jobs",
            "key_entities": ["jobs"],
            "filters": ["status = open"],
        })
        calls: list[str] = []

        def get_columns(table: str):
            calls.append(table)
            if table == "oim_jobs":
                return [ColumnHit(column="status", role="regular")]
            return [ColumnHit(column="id", role="identifier")]

        tag_candidates(
            slots,
            build_candidates([
                {
                    "table": "oim_jobs",
                    "rrf_score": 0.9,
                    "business_purpose": "Stores jobs",
                    "column_hits": [],
                },
                {
                    "table": "job_notes",
                    "rrf_score": 0.2,
                    "business_purpose": "Notes on jobs",
                    "column_hits": [],
                },
            ]),
            get_columns=get_columns,
        )
        assert calls == ["oim_jobs"]

    def test_not_called_when_payload_already_covers_hard_slots(self):
        slots = _slots({"metric": "total jobs", "key_entities": ["jobs"]})
        calls: list[str] = []

        def get_columns(table: str):
            calls.append(table)
            return []

        tag_candidates(
            slots,
            build_candidates([{
                "table": "oim_jobs",
                "rrf_score": 0.9,
                "business_purpose": "Stores jobs",
            }]),
            get_columns=get_columns,
        )
        assert calls == []

    def test_enriches_column_hits_before_tagging_remaining_slots(self):
        slots = _slots({
            "key_entities": ["orders"],
            "filters": ["status = open"],
        })

        def get_columns(table: str):
            return [{"column": "status", "role": "regular", "datatype": "varchar"}]

        cands = tag_candidates(
            slots,
            build_candidates([{
                "table": "orders",
                "rrf_score": 0.5,
                "business_purpose": "Customer orders",
                "column_hits": [],
            }]),
            get_columns=get_columns,
        )
        assert "filter:status" in _cover(cands, "orders")
        assert _by_table(cands)["orders"].column_hits[0].column == "status"


# ── metric column (non-count) ─────────────────────────────────────────────────


class TestNonCountMetric:
    def test_cover_strength_ranks_existing_evidence_tags(self):
        assert cover_strength(["glossary", "column_name"]) == 4
        assert cover_strength(["column_role:metric", "aggregation:SUM"]) == 3
        assert cover_strength(["aggregation:SUM", "column_name"]) == 2
        assert cover_strength(["column_name", "column:price"]) == 1
        assert cover_strength(["count_star"]) == 0

    def test_entity_table_does_not_cover_revenue_with_count_star(self):
        slots = _slots({"metric": "revenue", "key_entities": ["sellers"]})
        cands = tag_candidates(slots, build_candidates([{
            "table": "sellers",
            "rrf_score": 1.0,
            "business_purpose": "Marketplace sellers",
            "column_hits": [{"column": "seller_id"}],
        }]))
        assert "entity:sellers" in _cover(cands, "sellers")
        assert "metric:revenue" not in _cover(cands, "sellers")

    def test_role_metric_column_covers_named_metric(self):
        slots = _slots({"metric": "revenue", "key_entities": ["sales"]})
        cands = tag_candidates(slots, build_candidates([{
            "table": "order_items",
            "rrf_score": 0.8,
            "business_purpose": "Sales line items",
            "column_hits": [
                {"column": "line_revenue", "role": "metric", "aggregation": "SUM"},
            ],
        }]))
        assert "metric:revenue" in _cover(cands, "order_items")
        assert "column_role:metric" in _by_table(cands)["order_items"].cover_evidence["metric:revenue"]
        assert "column_name" in _by_table(cands)["order_items"].cover_evidence["metric:revenue"]

    def test_name_matched_measure_covers_without_metric_role(self):
        slots = _slots({
            "metric": "average review score",
            "key_entities": ["reviews"],
        })
        cands = tag_candidates(slots, build_candidates([{
            "table": "order_reviews",
            "rrf_score": 0.8,
            "business_purpose": "Post-purchase reviews",
            "column_hits": [
                {"column": "review_score", "role": "regular", "aggregation": "NONE"},
            ],
        }]))
        assert "metric:average_review_score" in _cover(cands, "order_reviews")
        assert "column_name" in _by_table(cands)["order_reviews"].cover_evidence[
            "metric:average_review_score"
        ]

    def test_rating_covers_average_review_score_on_reviews_table(self):
        slots = _slots({
            "metric": "average review score",
            "key_entities": ["reviews"],
        })
        cands = tag_candidates(slots, build_candidates([{
            "table": "customer_reviews",
            "rrf_score": 0.9,
            "business_purpose": "Product reviews and customer feedback",
            "column_hits": [
                {"column": "rating", "role": "regular", "aggregation": "NONE", "datatype": "INT"},
            ],
        }]))
        assert "entity:reviews" in _cover(cands, "customer_reviews")
        assert "metric:average_review_score" in _cover(cands, "customer_reviews")

    def test_price_and_payment_value_cover_revenue(self):
        slots = _slots({
            "metric": "revenue and average review score",
            "key_entities": ["products", "order_items", "order_reviews", "revenue"],
        })
        cands = tag_candidates(slots, build_candidates([
            {
                "table": "order_items",
                "rrf_score": 0.5,
                "business_purpose": "Order line items",
                "column_hits": [
                    {"column": "price", "role": "regular", "datatype": "DECIMAL"},
                    {"column": "product_id"},
                ],
            },
            {
                "table": "order_payments",
                "rrf_score": 0.4,
                "column_hits": [
                    {"column": "payment_value", "role": "regular", "datatype": "DECIMAL"},
                ],
            },
            {
                "table": "order_reviews",
                "rrf_score": 0.8,
                "business_purpose": "order feedback, customer ratings",
                "column_hits": [
                    {"column": "review_score", "role": "regular", "aggregation": "NONE"},
                ],
            },
        ]))
        assert "entity:revenue" not in {s.slot_id for s in slots}
        assert "metric:revenue" in _cover(cands, "order_items")
        assert "metric:revenue" in _cover(cands, "order_payments")
        assert "metric:average_review_score" in _cover(cands, "order_reviews")
        assert "metric:revenue" not in _cover(cands, "order_reviews")

    def test_metric_definition_rejects_alternative_money_column(self):
        slots = _slots({
            "metric": "revenue",
            "key_entities": [],
        })
        slot = next(slot for slot in slots if slot.slot_id == "metric:revenue")
        slot.source = "metric_definition"
        slot.table_hint = "order_payments"
        slot.column_hint = "payment_value"
        slot.aggregation_hint = "SUM"
        cands = tag_candidates(slots, build_candidates([
            {
                "table": "order_items",
                "column_hits": [{"column": "price", "role": "metric"}],
            },
            {
                "table": "order_payments",
                "column_hits": [{"column": "payment_value", "role": "metric"}],
            },
        ]))
        assert "metric:revenue" not in _cover(cands, "order_items")
        assert "metric:revenue" in _cover(cands, "order_payments")

    def test_owned_customer_city_rejects_seller_table(self):
        slots = _slots({
            "metric": "count",
            "key_entities": ["customers"],
            "dimensions": ["city"],
        })
        cands = tag_candidates(slots, build_candidates([
            {
                "table": "customers",
                "business_purpose": "customer records",
                "column_hits": [{"column": "customer_city"}],
            },
            {
                "table": "sellers",
                "business_purpose": "seller records",
                "column_hits": [{"column": "seller_city"}],
            },
        ]))
        assert "dimension:city" in _cover(cands, "customers")
        assert "dimension:city" not in _cover(cands, "sellers")

    def test_translation_lookup_covers_explicit_display_slot(self):
        slots = _slots({
            "metric": "revenue",
            "key_entities": ["products"],
            "dimensions": ["English product category"],
            "intent_summary": "Use translated English product category labels",
        })
        cands = tag_candidates(slots, build_candidates([{
            "table": "product_category_translation",
            "table_type": "lookup translation",
            "business_purpose": "English labels for product categories",
            "column_hits": [{
                "column": "product_category_name_english",
                "semantic_label": "English product category label",
            }],
        }]))
        assert "display:product_category" in _cover(cands, "product_category_translation")

    def test_review_score_covers_customer_ratings_metric(self):
        slots = _slots({
            "metric": "revenue and customer ratings",
            "key_entities": ["sellers", "revenue", "customer ratings"],
            "dimensions": ["seller"],
        })
        cands = tag_candidates(slots, build_candidates([
            {
                "table": "order_reviews",
                "rrf_score": 0.04,
                "business_purpose": (
                    "Also known as: order feedback, post-purchase reviews, "
                    "customer ratings."
                ),
                "column_hits": [
                    {"column": "review_score", "role": "regular", "aggregation": "NONE"},
                    {"column": "review_comment_message"},
                    {"column": "order_id"},
                ],
            },
            {
                "table": "customer_reviews",
                "rrf_score": 0.02,
                "business_purpose": "Product reviews and customer feedback",
                "column_hits": [
                    {"column": "rating", "role": "regular", "aggregation": "NONE"},
                    {"column": "customer_id"},
                ],
            },
            {
                "table": "sellers",
                "rrf_score": 0.02,
                "business_purpose": "Sellers contains seller master information",
                "column_hits": [{"column": "seller_id"}, {"column": "seller_city"}],
            },
            {
                "table": "order_items",
                "rrf_score": 0.019,
                "column_hits": [
                    {"column": "price", "role": "regular", "datatype": "DECIMAL"},
                    {"column": "seller_id"},
                ],
            },
        ]))
        assert {s.slot_id for s in slots} == {
            "metric:revenue",
            "metric:customer_ratings",
            "entity:sellers",
            "dimension:seller",
        }
        assert "metric:customer_ratings" in _cover(cands, "order_reviews")
        assert "metric:customer_ratings" in _cover(cands, "customer_reviews")
        assert "metric:customer_ratings" not in _cover(cands, "sellers")
        assert "metric:customer_ratings" not in _cover(cands, "order_items")
        assert "metric:revenue" in _cover(cands, "order_items")
        assert "entity:sellers" in _cover(cands, "sellers")


class TestFalseProductCoverage:
    _REVIEW_PURPOSE = (
        "This is a transactional feedback table that records customer sentiment "
        "and product experience over time. Also known as: product reviews, "
        "customer feedback, ratings, product feedback, user reviews."
    )
    _PRODUCT_PURPOSE = (
        "Products represents the product master data, describing each item sold "
        "along with category, descriptive attributes, media count, and physical "
        "dimensions."
    )

    def _cands(self):
        slots = _slots({
            "metric": "average review score",
            "key_entities": ["products", "reviews", "product categories"],
            "dimensions": ["product category"],
        })
        return slots, tag_candidates(slots, build_candidates([
            {
                "table": "customer_reviews",
                "rrf_score": 0.9,
                "business_purpose": self._REVIEW_PURPOSE,
                "column_hits": [
                    {"column": "rating", "role": "regular", "aggregation": "NONE"},
                    {"column": "product_id"},
                    {"column": "review_text"},
                ],
            },
            {
                "table": "products",
                "rrf_score": 0.5,
                "business_purpose": self._PRODUCT_PURPOSE,
                "column_hits": [
                    {"column": "product_id"},
                    {"column": "product_category_name"},
                ],
            },
        ]))

    def test_reviews_purpose_does_not_cover_products_or_categories(self):
        _, cands = self._cands()
        covered = _cover(cands, "customer_reviews")
        assert "entity:reviews" in covered
        assert "entity:products" not in covered
        assert "entity:product_categories" not in covered
        assert "dimension:product_category" not in covered

    def test_product_id_does_not_cover_product_category_dimension(self):
        _, cands = self._cands()
        evidence = _by_table(cands)["customer_reviews"].cover_evidence
        assert "dimension:product_category" not in evidence

    def test_products_covers_category_dimension_and_entities(self):
        _, cands = self._cands()
        covered = _cover(cands, "products")
        assert "entity:products" in covered
        assert "entity:product_categories" in covered
        assert "dimension:product_category" in covered
        assert "column_name" in _by_table(cands)["products"].cover_evidence[
            "dimension:product_category"
        ]


def test_time_slot_picks_job_date_by_name_without_datatype():
    from nlsql.commitment.types import SchemaCandidate

    slots = _slots({"metric": "sales", "key_entities": ["jobs"], "time_range": "this month"})
    cand = SchemaCandidate(
        table="oim_jobs",
        rrf_score=1.0,
        column_hits=[
            ColumnHit(column="job_id", datatype="int"),
            ColumnHit(column="job_date"),
            ColumnHit(column="cancelled_date", datatype="datetime"),
        ],
    )
    tag_candidates(slots, [cand])
    time_id = next(s.slot_id for s in slots if s.slot_type == "time")
    assert time_id in cand.slots_coverable
    assert "column:job_date" in cand.cover_evidence[time_id]


def test_time_slot_prefers_order_date_over_created_at():
    from nlsql.commitment.types import SchemaCandidate

    slots = _slots({
        "metric": "count",
        "key_entities": ["orders"],
        "time_range": "this month",
    })
    cand = SchemaCandidate(
        table="sales_order",
        rrf_score=1.0,
        column_hits=[
            ColumnHit(column="id", datatype="int"),
            ColumnHit(column="created_at", datatype="datetime"),
            ColumnHit(column="order_date", datatype="date"),
            ColumnHit(column="updated_at", datatype="datetime"),
        ],
    )
    tag_candidates(slots, [cand])
    time_id = next(s.slot_id for s in slots if s.slot_type == "time")
    assert "column:order_date" in cand.cover_evidence[time_id]
    assert "column:created_at" not in cand.cover_evidence[time_id]


class TestTotalRevenueCoverage:
    def test_invoice_items_covers_total_revenue_not_contacts(self):
        slots = _slots({
            "metric": "total revenue",
            "key_entities": ["revenue"],
        })
        assert {s.slot_id for s in slots} == {"metric:revenue"}
        cands = tag_candidates(slots, build_candidates([
            {
                "table": "invoice_items",
                "rrf_score": 0.02,
                "column_hits": [
                    {"column": "total", "datatype": "DECIMAL"},
                    {"column": "unit_price", "datatype": "DECIMAL"},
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
        ]))
        assert "metric:revenue" in _cover(cands, "invoice_items")
        assert "metric:revenue" not in _cover(cands, "contacts")
        assert "metric:count" not in {s.slot_id for s in slots}

    def test_count_token_does_not_match_discount(self):
        from nlsql.commitment.tagging import _tokens_match

        assert _tokens_match("count", "discount") is False
        assert _tokens_match("count", "attachment_count") is True
        assert _tokens_match("revenue", "line_revenue") is True


class TestLeftoverSlotBlocks:
    def test_untaggable_entity_does_not_block(self):
        from nlsql.commitment.tagging import leftover_slot_blocks
        from nlsql.commitment.types import RequirementSlot

        slot = RequirementSlot(
            slot_type="entity",
            value="delivery dates",
            normalized="delivery_dates",
            hardness="hard",
        )
        assert leftover_slot_blocks(slot, []) is False
        assert leftover_slot_blocks(slot, {"entity:delivery_dates"}) is True

    def test_subject_missing_ignores_attribute_entities(self):
        from nlsql.commitment.tagging import leftover_subject_missing
        from nlsql.commitment.types import RequirementSlot

        orders = RequirementSlot(
            slot_type="entity",
            value="orders",
            normalized="orders",
            hardness="hard",
        )
        dates = RequirementSlot(
            slot_type="entity",
            value="delivery dates",
            normalized="delivery_dates",
            hardness="hard",
        )
        assert leftover_subject_missing([orders, dates], {"entity:delivery_dates"}) is False
        assert leftover_subject_missing([orders, dates], {
            "entity:orders",
            "entity:delivery_dates",
        }) is True
        assert leftover_subject_missing([dates], {"entity:delivery_dates"}) is False


class TestTimeGrain:
    def test_delivery_times_is_not_a_time_grain(self):
        from nlsql.commitment.tagging import _is_time_grain

        assert _is_time_grain("delivery_times") is False
        assert _is_time_grain("month") is True

    def test_duration_metric_needs_two_temporal_columns(self):
        from nlsql.commitment.tagging import is_duration_metric

        slots = _slots({
            "metric": "average delivery time",
            "key_entities": ["orders"],
        })
        metric = next(slot for slot in slots if slot.slot_type == "metric")
        assert is_duration_metric(metric) is True
        cands = tag_candidates(slots, build_candidates([
            {
                "table": "reviews",
                "rrf_score": 0.4,
                "column_hits": [{"column": "review_date", "datatype": "datetime"}],
            },
            {
                "table": "orders",
                "rrf_score": 0.9,
                "column_hits": [
                    {"column": "purchased_at", "datatype": "datetime"},
                    {
                        "column": "delivered_at",
                        "role": "temporal",
                        "datatype": "datetime",
                    },
                ],
            },
        ]))
        assert metric.slot_id not in _cover(cands, "reviews")
        assert metric.slot_id in _cover(cands, "orders")
