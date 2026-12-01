"""Tests for KB-down incomplete grounding signals."""

from nlsql.commitment.types import RequirementSlot
from nlsql.fallback.grounding_signals import (
    blocking_uncovered_slot_ids,
    kb_embedding_incomplete_grounding,
)


def _slot(
    slot_id: str,
    slot_type: str,
    *,
    status: str = "uncovered",
    hardness: str = "hard",
) -> RequirementSlot:
    return RequirementSlot(
        slot_id=slot_id,
        slot_type=slot_type,
        value=slot_id.split(":", 1)[-1],
        normalized=slot_id.split(":", 1)[-1],
        hardness=hardness,
        status=status,
    )


def test_blocking_uncovered_ignores_sql_derived_time_slots():
    slots = [
        _slot("entity:orders", "entity", status="covered"),
        _slot("time:last_year", "time", status="uncovered"),
    ]
    assert blocking_uncovered_slot_ids(slots, ["time:last_year"]) == []


def test_blocking_uncovered_includes_metric_and_entity():
    slots = [
        _slot("entity:products", "entity", status="covered"),
        _slot("metric:units_sold", "metric", status="uncovered"),
        _slot("entity:sales", "entity", status="uncovered"),
    ]
    assert blocking_uncovered_slot_ids(
        slots,
        ["metric:units_sold", "entity:sales"],
    ) == ["metric:units_sold", "entity:sales"]


def test_kb_embedding_incomplete_grounding_from_state():
    state = {
        "kb_embedding_unavailable": True,
        "requirement_slots": [
            {
                "slot_id": "entity:products",
                "slot_type": "entity",
                "value": "products",
                "normalized": "products",
                "hardness": "hard",
                "status": "covered",
                "covered_by": "products",
            },
            {
                "slot_id": "metric:units_sold",
                "slot_type": "metric",
                "value": "units sold",
                "normalized": "units_sold",
                "hardness": "hard",
                "status": "uncovered",
            },
        ],
    }
    assert kb_embedding_incomplete_grounding(state) is True


def test_kb_embedding_complete_when_all_hard_slots_covered():
    state = {
        "kb_embedding_unavailable": True,
        "requirement_slots": [
            {
                "slot_id": "entity:orders",
                "slot_type": "entity",
                "value": "orders",
                "normalized": "orders",
                "hardness": "hard",
                "status": "covered",
                "covered_by": "orders",
            },
        ],
    }
    assert kb_embedding_incomplete_grounding(state) is False
