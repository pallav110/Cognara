from unittest.mock import AsyncMock, patch

import pytest

from nlsql.clarification_answers import unwrap_clarification_answer
from nlsql.commitment.tagging import tag_candidates
from nlsql.commitment.types import ColumnHit, RequirementSlot, SchemaCandidate
from nlsql.dimension_clarification import (
    build_dimension_clarification,
    dimension_column_hints,
    select_dimension_clarification_option,
)


def _state():
    return {
        "query": "Which vendor type has the highest vendor organization count?",
        "company_code": "MAVEN_JUNE",
        "connection_id": "254",
        "user_id": "144",
        "db_session_id": 4899,
        "structured_intent": {
            "metric": "vendor_organization_count",
            "dimensions": ["vendor_type"],
            "key_entities": ["vendor"],
        },
        "runtime_metric_binding": {
            "metric_name": "vendor_organization_count",
            "table": "purchase_orders",
            "column": "vendor_fk",
            "aggregation": "COUNT_DISTINCT",
            "bound": True,
        },
        "grounding_failure": {
            "code": "COLUMN_NOT_FOUND",
            "details": {"uncovered_slot_ids": ["dimension:vendor_type"]},
        },
        "requirement_slots": [{
            "slot_id": "dimension:vendor_type",
            "slot_type": "dimension",
            "value": "vendor_type",
            "normalized": "vendor_type",
        }],
        "grounding_candidates": [
            {
                "table": "inventory_items_parent",
                "rrf_score": 1.0,
                "column_hits": [{"column": "vendor_type", "role": "dimension"}],
            },
            {
                "table": "purchase_orders",
                "rrf_score": 0.66,
                "column_hits": [{"column": "vendor_type", "role": "dimension"}],
            },
        ],
        "grounding_conflict": {
            "entity": "all",
            "hint_table": None,
            "semantic_table": None,
        },
        "hints": {"table_hints": [], "column_hints": []},
        "clarification_pairs": [],
    }


def test_explicit_dimension_becomes_an_exact_column_hint():
    assert dimension_column_hints(_state()["requirement_slots"]) == ["vendor_type"]


def test_dimension_choices_prefer_the_selected_metric_owner_table():
    clarification = build_dimension_clarification(_state())

    assert clarification["options"][0]["binding"] == {
        "dimension_name": "vendor_type",
        "table": "purchase_orders",
        "column": "vendor_type",
        "bound": True,
        "binding_authority": "user_clarification",
    }
    assert clarification["options"][1]["binding"]["table"] == "inventory_items_parent"


def test_dimension_choice_accepts_frontend_answer_envelope():
    clarification = build_dimension_clarification(_state())

    selected = select_dimension_clarification_option(
        '{"answers":[{"answer":"Vendor type from purchase orders"}]}',
        clarification,
    )

    assert selected["binding"]["table"] == "purchase_orders"
    assert unwrap_clarification_answer(
        '{"answers":[{"answer":"vendor_type"}]}'
    ) == "vendor_type"


def test_selected_dimension_binding_only_covers_the_selected_table_column():
    slot = RequirementSlot(
        slot_type="dimension",
        value="vendor category",
        normalized="vendor_category",
        table_hint="purchase_orders",
        column_hint="vendor_type",
        binding_authority="user_clarification",
    )
    candidates = [
        SchemaCandidate(
            table="purchase_orders",
            column_hits=[ColumnHit(column="vendor_type", role="dimension")],
        ),
        SchemaCandidate(
            table="inventory_items_parent",
            column_hits=[ColumnHit(column="vendor_type", role="dimension")],
        ),
    ]

    tag_candidates([slot], candidates)

    assert candidates[0].slots_coverable == ["dimension:vendor_category"]
    assert candidates[0].cover_evidence["dimension:vendor_category"] == [
        "user_clarification",
        "column:vendor_type",
    ]
    assert candidates[1].slots_coverable == []


@pytest.mark.asyncio
async def test_conflict_interrupt_resumes_with_dimension_binding_and_pending_feedback():
    from nlsql.supervisor.conflict_interrupt import conflict_interrupt_node

    state = _state()
    capture = AsyncMock(return_value=502)
    refresh = AsyncMock(return_value={
        "structured_intent": state["structured_intent"],
        "session_goal": "vendor ranking",
    })
    with patch(
        "nlsql.supervisor.conflict_interrupt.interrupt",
        return_value=(
            '{"answers":[{"answer":"Vendor type from purchase orders"}]}'
        ),
    ), patch(
        "nlsql.supervisor.conflict_interrupt.adispatch_custom_event",
        new=AsyncMock(),
    ), patch(
        "nlsql.supervisor.conflict_interrupt.refresh_intent_after_clarification",
        new=refresh,
    ), patch(
        "nlsql.supervisor.conflict_interrupt.capture_pending_dimension_clarification",
        new=capture,
    ):
        result = await conflict_interrupt_node(
            state,
            config={"configurable": {"db": object()}},
        )

    assert result["runtime_dimension_bindings"] == [{
        "dimension_name": "vendor_type",
        "table": "purchase_orders",
        "column": "vendor_type",
        "bound": True,
        "binding_authority": "user_clarification",
    }]
    assert result["grounding_failure"] is None
    assert result["hints"]["table_hints"] == ["purchase_orders"]
    assert result["hints"]["column_hints"] == ["vendor_type"]
    assert result["clarification_pairs"][0]["source"] == "dimension_clarification"
    capture.assert_awaited_once()
