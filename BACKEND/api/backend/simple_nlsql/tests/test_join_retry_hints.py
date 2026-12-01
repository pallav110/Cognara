"""Tests for join-topology retry hints."""

from __future__ import annotations

from simple_nlsql.nodes.sql_from_evidence import _retry_feedback
from simple_nlsql.schema_explorer.join_retry_hints import (
    JOIN_GUARDRAIL_RETRY_HINT,
    is_join_guardrail_error,
    join_guardrail_retry_hints,
)


def test_is_join_guardrail_error_detects_unapproved_join():
    assert is_join_guardrail_error("Unapproved join: order_items ↔ order_reviews")
    assert is_join_guardrail_error("Use only these approved join paths:")
    assert not is_join_guardrail_error("SQL uses wrong metric column")


def test_join_guardrail_retry_hints_appended_once():
    errors = [
        "Validator error: Unapproved join: order_items ↔ order_reviews",
        "Use only these approved join paths:\n  - order_items ↔ orders",
    ]
    hints = join_guardrail_retry_hints(errors)
    assert hints == [JOIN_GUARDRAIL_RETRY_HINT]


def test_retry_feedback_adds_join_topology_hint():
    state = {
        "validation_errors": [
            "Unapproved join: order_items ↔ order_reviews (not in approved join paths)",
            "Use only these approved join paths:\n  - order_items ↔ orders",
        ],
        "reflection_strategy": "",
        "reflection_feedback": [],
    }
    hints = _retry_feedback(state)
    assert any("route through the hub table" in hint for hint in hints)
    assert hints.count(JOIN_GUARDRAIL_RETRY_HINT) == 1
