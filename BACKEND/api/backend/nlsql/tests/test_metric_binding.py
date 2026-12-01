from nlsql.commitment.metric_binding import bind_metric_definitions
from nlsql.commitment.slots import build_requirement_slots


def _metric_slots(metric: str):
    return build_requirement_slots({
        "metric": metric,
        "dimensions": [],
        "filters": [],
        "time_range": "",
        "key_entities": [],
    }).slots


def test_unique_bound_metric_becomes_authoritative():
    slots = _metric_slots("total revenue")
    decision = bind_metric_definitions(slots, [{
        "metric_name": "revenue",
        "table": "order_payments",
        "column": "payment_value",
        "aggregation": "SUM",
        "bound": True,
    }], ["order_payments", "order_items"])

    slot = slots[0]
    assert decision.conflicts == []
    assert decision.bindings[slot.slot_id]["table"] == "order_payments"
    assert slot.source == "metric_definition"
    assert slot.table_hint == "order_payments"
    assert slot.column_hint == "payment_value"
    assert slot.aggregation_hint == "SUM"


def test_unbound_metric_is_not_authoritative():
    slots = _metric_slots("revenue")
    decision = bind_metric_definitions(slots, [{
        "metric_name": "revenue",
        "table": "order_payments",
        "column": "payment_value",
        "aggregation": "SUM",
        "bound": False,
    }], ["order_payments"])

    assert decision.bindings == {}
    assert slots[0].source == "structured_intent"


def test_conflicting_approved_metric_definitions_are_not_silently_selected():
    slots = _metric_slots("revenue")
    decision = bind_metric_definitions(slots, [
        {
            "metric_name": "revenue",
            "table": "order_payments",
            "column": "payment_value",
            "aggregation": "SUM",
            "bound": True,
        },
        {
            "metric_name": "revenue",
            "table": "order_items",
            "column": "price",
            "aggregation": "SUM",
            "bound": True,
        },
    ], ["order_payments", "order_items"])

    assert decision.bindings == {}
    assert len(decision.conflicts) == 1
    assert slots[0].source == "structured_intent"
    assert slots[0].binding_authority == "conflicting_approved_metrics"


def test_user_clarification_binding_is_not_overwritten_by_retrieval():
    slots = _metric_slots("vendor organization count")
    slot = slots[0]
    slot.source = "metric_definition"
    slot.table_hint = "purchase_orders"
    slot.column_hint = "vendor_fk"
    slot.aggregation_hint = "COUNT_DISTINCT"
    slot.binding_authority = "user_clarification"

    decision = bind_metric_definitions(slots, [{
        "metric_name": "vendor organization count",
        "table": "groups",
        "column": "id",
        "aggregation": "COUNT",
        "bound": True,
    }], ["purchase_orders", "groups"])

    assert decision.bindings == {}
    assert slot.table_hint == "purchase_orders"
    assert slot.column_hint == "vendor_fk"
    assert slot.aggregation_hint == "COUNT_DISTINCT"
