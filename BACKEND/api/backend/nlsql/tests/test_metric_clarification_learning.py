from nlsql.metric_clarification import (
    build_metric_clarification,
    select_metric_clarification_option,
)
from nlsql.commitment.metric_binding import bind_metric_definitions
from nlsql.commitment.slots import build_requirement_slots
from nlsql.commitment.tagging import tag_candidates
from nlsql.commitment.types import ColumnHit, SchemaCandidate
import pytest
from unittest.mock import AsyncMock, patch


def _state():
    return {
        "structured_intent": {
            "metric": "vendor_organization_count",
            "dimensions": ["vendor_type"],
            "key_entities": ["vendor"],
        },
        "grounding_failure": {
            "code": "AMBIGUOUS_METRIC",
            "details": {"uncovered_slot_ids": ["metric:vendor_organization_count"]},
        },
        "requirement_slots": [{
            "slot_id": "metric:vendor_organization_count",
            "slot_type": "metric",
            "value": "vendor_organization_count",
            "normalized": "vendor_organization_count",
        }],
        "grounding_candidates": [{
            "table": "purchase_orders",
            "rrf_score": 1.0,
            "primary_key": ["id"],
            "column_hits": [
                {"column": "id", "role": "identifier", "is_primary": True},
                {"column": "vendor_fk", "role": "identifier", "is_foreign": True},
                {"column": "vendor_type", "role": "dimension"},
            ],
        }],
    }


def test_vendor_count_gets_business_choices_and_typed_bindings():
    clarification = build_metric_clarification(_state())

    assert clarification["question"] == "What should 'vendor organization count' count?"
    assert [option["label"] for option in clarification["options"]] == [
        "Count distinct vendor organizations",
        "Count records in purchase orders",
    ]
    assert clarification["options"][0]["binding"] == {
        "metric_name": "vendor_organization_count",
        "table": "purchase_orders",
        "column": "vendor_fk",
        "aggregation": "COUNT_DISTINCT",
        "formula": "COUNT(DISTINCT vendor_fk)",
        "null_handling": "IGNORE",
        "bound": True,
        "binding_authority": "user_clarification",
    }


def test_metric_choice_accepts_label_number_and_business_wording():
    clarification = build_metric_clarification(_state())

    assert select_metric_clarification_option("1", clarification)["binding"]["column"] == "vendor_fk"
    assert select_metric_clarification_option(
        "Count distinct vendor organizations", clarification
    )["binding"]["aggregation"] == "COUNT_DISTINCT"
    assert select_metric_clarification_option(
        "count every row", clarification
    )["binding"]["aggregation"] == "COUNT"
    assert select_metric_clarification_option(
        "unique vendor organizations", clarification
    )["binding"]["aggregation"] == "COUNT_DISTINCT"
    assert select_metric_clarification_option(
        {"id": "rows:purchase_orders:id"}, clarification
    )["binding"]["aggregation"] == "COUNT"
    assert select_metric_clarification_option(
        '{"answers":[{"answer":"number of vendor organizations"}]}',
        clarification,
    )["binding"]["aggregation"] == "COUNT_DISTINCT"


def test_duplicate_metric_labels_include_the_source_table():
    state = _state()
    state["grounding_candidates"].append({
        "table": "inventory_items_parent",
        "rrf_score": 0.9,
        "primary_key": ["id"],
        "column_hits": [
            {"column": "id", "role": "identifier", "is_primary": True},
            {"column": "vendor_fk", "role": "identifier", "is_foreign": True},
            {"column": "vendor_type", "role": "dimension"},
        ],
    })

    clarification = build_metric_clarification(state)
    distinct_labels = [
        option["label"]
        for option in clarification["options"]
        if option["binding"]["aggregation"] == "COUNT_DISTINCT"
    ]

    assert len(distinct_labels) == len(set(distinct_labels))
    assert any("purchase orders" in label for label in distinct_labels)


def test_non_count_metric_does_not_receive_count_choices():
    state = _state()
    state["requirement_slots"][0]["value"] = "average_order_value"
    state["requirement_slots"][0]["normalized"] = "average_order_value"
    state["requirement_slots"][0]["slot_id"] = "metric:average_order_value"
    state["grounding_failure"]["details"]["uncovered_slot_ids"] = [
        "metric:average_order_value"
    ]

    assert build_metric_clarification(state) == {}


def test_selected_binding_closes_the_previously_uncovered_metric_slot():
    intent = _state()["structured_intent"]
    slots = build_requirement_slots({
        **intent,
        "filters": [],
        "time_range": "",
    }).slots
    clarification = build_metric_clarification(_state())
    binding = clarification["options"][0]["binding"]
    decision = bind_metric_definitions(slots, [binding], ["purchase_orders"])
    for slot in slots:
        if slot.slot_id in decision.bindings:
            slot.binding_authority = "user_clarification"
    candidate = SchemaCandidate(
        table="purchase_orders",
        business_purpose="purchase orders for vendors",
        primary_key=["id"],
        column_hits=[
            ColumnHit(column="id", role="identifier", is_primary=True),
            ColumnHit(column="vendor_fk", role="metric", is_foreign=True),
            ColumnHit(column="vendor_type", role="dimension"),
        ],
    )

    tag_candidates(slots, [candidate])

    assert {slot.slot_id for slot in slots if slot.slot_type in ("metric", "dimension")} <= set(candidate.slots_coverable)


@pytest.mark.asyncio
async def test_conflict_interrupt_resumes_with_runtime_binding_and_feedback_proposal():
    from nlsql.supervisor.conflict_interrupt import conflict_interrupt_node

    state = {
        **_state(),
        "query": "Which vendor type has the highest vendor organization count?",
        "company_code": "MAVEN_JUNE",
        "connection_id": "254",
        "user_id": "144",
        "db_session_id": 4883,
        "grounding_conflict": {
            "entity": "all",
            "hint_table": None,
            "semantic_table": None,
        },
        "hints": {"table_hints": [], "column_hints": []},
        "clarification_pairs": [],
    }
    capture = AsyncMock(return_value=501)
    refresh = AsyncMock(return_value={
        "structured_intent": state["structured_intent"],
        "session_goal": "vendor ranking",
    })
    with patch(
        "nlsql.supervisor.conflict_interrupt.interrupt",
        return_value="Count distinct vendor organizations",
    ), patch(
        "nlsql.supervisor.conflict_interrupt.adispatch_custom_event",
        new=AsyncMock(),
    ), patch(
        "nlsql.supervisor.conflict_interrupt.refresh_intent_after_clarification",
        new=refresh,
    ), patch(
        "nlsql.supervisor.conflict_interrupt.capture_pending_metric_clarification",
        new=capture,
    ):
        result = await conflict_interrupt_node(
            state,
            config={"configurable": {"db": object()}},
        )

    assert result["runtime_metric_binding"]["table"] == "purchase_orders"
    assert result["runtime_metric_binding"]["column"] == "vendor_fk"
    assert result["runtime_metric_binding"]["aggregation"] == "COUNT_DISTINCT"
    assert result["grounding_failure"] is None
    assert result["hints"]["table_hints"] == ["purchase_orders"]
    assert result["hints"]["column_hints"] == ["vendor_fk"]
    assert result["clarification_pairs"][0]["source"] == "metric_clarification"
    capture.assert_awaited_once()
