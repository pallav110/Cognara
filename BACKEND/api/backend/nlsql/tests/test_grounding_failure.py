from nlsql.commitment.types import RequirementSlot
from nlsql.grounding_failure import classify_grounding_failure


def _slot(slot_type, value):
    return RequirementSlot(
        slot_type=slot_type,
        value=value,
        normalized=value.replace(" ", "_").lower(),
    )


def test_known_table_with_missing_time_returns_temporal_error_not_table_prompt():
    slot = _slot("time", "2018")
    failure = classify_grounding_failure(
        status="abstain",
        slots=[slot],
        uncovered_slot_ids=[slot.slot_id],
        candidate_tables=["orders"],
        committed_tables=["orders"],
    )
    assert failure["code"] == "TEMPORAL_FIELD_NOT_RESOLVED"
    assert "orders" in failure["message"]
    assert "specify" not in failure["message"].lower()


def test_catalog_outage_is_retryable_and_not_misclassified_as_missing_table():
    failure = classify_grounding_failure(
        status="abstain",
        slots=[_slot("entity", "jobs")],
        uncovered_slot_ids=[],
        candidate_tables=["jobs"],
        committed_tables=["jobs"],
        catalog_reason="live_introspection_failed",
        missing_catalog_tables=["jobs"],
    )
    assert failure["code"] == "SCHEMA_CATALOG_UNAVAILABLE"
    assert failure["retryable"] is True


def test_filter_failure_names_the_tables_it_found():
    slot = _slot("filter", "vendor type")
    failure = classify_grounding_failure(
        status="abstain",
        slots=[slot],
        uncovered_slot_ids=[slot.slot_id],
        candidate_tables=["vendors", "organizations"],
        committed_tables=["vendors"],
    )
    assert failure["code"] == "FILTER_VALUE_NOT_RESOLVED"
    assert "vendors" in failure["message"]


def test_metric_failure_names_the_tables_it_found():
    slot = _slot("metric", "vendor_organization_count")
    failure = classify_grounding_failure(
        status="abstain",
        slots=[slot],
        uncovered_slot_ids=[slot.slot_id],
        candidate_tables=["vendors"],
        committed_tables=["vendors"],
    )
    assert failure["code"] == "AMBIGUOUS_METRIC"
    assert "vendors" in failure["message"]
