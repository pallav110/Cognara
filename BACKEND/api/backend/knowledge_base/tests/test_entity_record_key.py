"""Issue 5 — canonical entity record_key encoding and submit normalization."""

import pytest

from knowledge_base.governance.utils import (
    column_record_key_segment,
    generate_entity_key,
    resolve_entity_record_key,
)
from knowledge_base.governance.review_service import (
    normalize_review_decisions,
    validate_complete_decision_set,
)
from knowledge_base.hitl.schemas import FinalReviewDecision
from knowledge_base.governance.review_service import ReviewValidationError


def test_column_with_brackets_uses_hashed_segment():
    col = "media_files['attachments']"
    seg = column_record_key_segment(col)
    assert seg.startswith("h_")
    assert len(seg) == 18  # h_ + 16 hex
    key = generate_entity_key("column", "task_chat_messages", col)
    assert key == f"entity:column:task_chat_messages:{seg}"
    assert "[" not in key
    assert "'" not in key


def test_plain_column_uses_canon_ident():
    key = generate_entity_key("column", "orders", "Customer_ID")
    assert key == "entity:column:orders:customer_id"


def test_resolve_entity_record_key_column():
    col = "media_files['attachments']"
    expected = generate_entity_key("column", "t", col)
    assert resolve_entity_record_key("column", "t", col) == expected


def test_normalize_review_decisions_item_id_wins_over_truncated_key():
    staged = [
        {
            "item_id": "item_entity_99",
            "record_key": "entity:column:task_chat_messages:h_abc123def4567890",
            "status_label": "pending_approval",
        },
    ]
    decisions = [
        FinalReviewDecision(
            item_id="item_entity_99",
            record_key="entity:column:task_chat_messages:media_files['",
            action="approve",
        ),
    ]
    normalized = normalize_review_decisions(staged, decisions)
    validate_complete_decision_set(staged, normalized, autofill_missing=False)
    assert normalized[0].record_key == staged[0]["record_key"]


def test_submit_item_id_only_without_record_key():
    staged = [
        {
            "item_id": "item_entity_1",
            "record_key": "entity:column:t:h_deadbeefcafebabe",
            "status_label": "pending_approval",
        },
    ]
    decisions = [
        FinalReviewDecision(item_id="item_entity_1", action="approve"),
    ]
    normalized = normalize_review_decisions(staged, decisions)
    validate_complete_decision_set(staged, normalized, autofill_missing=False)


def test_unknown_item_still_fails():
    staged = [
        {
            "item_id": "item_entity_1",
            "record_key": "entity:column:t:h_abcd",
            "status_label": "pending_approval",
        },
    ]
    with pytest.raises(ReviewValidationError) as exc:
        validate_complete_decision_set(
            staged,
            [FinalReviewDecision(item_id="item_entity_999", action="approve")],
            autofill_missing=False,
        )
    assert exc.value.code == "unknown_item"
