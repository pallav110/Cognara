"""Tests for constrained lite-LLM leftover-slot recovery."""
import pytest

from nlsql.commitment.advisory import (
    AdvisoryHit,
    advise_slot_coverage,
    apply_advisory_coverage,
)
from nlsql.commitment.candidates import build_candidates
from nlsql.commitment.slots import build_requirement_slots
from nlsql.commitment.types import RequirementSlot


def _slots():
    return build_requirement_slots({
        "metric": "revenue",
        "key_entities": ["customers"],
    }).slots


def _candidates():
    return build_candidates([
        {
            "table": "invoice_items",
            "rrf_score": 0.2,
            "column_hits": [{"column": "unit_price", "datatype": "DECIMAL"}],
        },
        {
            "table": "contacts",
            "rrf_score": 0.1,
            "business_purpose": "customer directory",
            "column_hits": [{"column": "contact_id"}],
        },
    ])


@pytest.mark.asyncio
async def test_advisory_keeps_only_known_tables_and_leftover_slots():
    slots = _slots()
    candidates = _candidates()

    async def fake_invoke(_prompt: str):
        return [
            {"table": "contacts", "slot_id": "entity:customers", "evidence": "purpose"},
            {"table": "ghost", "slot_id": "entity:customers"},
            {"table": "invoice_items", "slot_id": "metric:invented"},
        ]

    hits = await advise_slot_coverage(
        slots,
        candidates,
        ["entity:customers"],
        invoke=fake_invoke,
    )
    assert [(hit.table, hit.slot_id) for hit in hits] == [
        ("contacts", "entity:customers"),
    ]


def test_apply_advisory_adds_lite_llm_evidence_only():
    candidates = _candidates()
    applied = apply_advisory_coverage(
        candidates,
        [AdvisoryHit(table="contacts", slot_id="entity:customers")],
        allowed_slot_ids=["entity:customers"],
    )
    by_table = {candidate.table: candidate for candidate in candidates}
    assert applied == 1
    assert "entity:customers" in by_table["contacts"].slots_coverable
    assert by_table["contacts"].cover_evidence["entity:customers"] == ["lite_llm"]
    assert "entity:customers" not in by_table["invoice_items"].slots_coverable


@pytest.mark.asyncio
async def test_advisory_failure_returns_no_hits():
    async def broken(_prompt: str):
        raise RuntimeError("llm down")

    hits = await advise_slot_coverage(
        [RequirementSlot(
            slot_type="entity",
            value="jobs",
            normalized="jobs",
            hardness="hard",
            source="structured_intent",
        )],
        _candidates(),
        ["entity:jobs"],
        invoke=broken,
    )
    assert hits == []
