"""Tests that non-feedback table hints do not trigger stale_hint interrupts."""
from nlsql.supervisor.grounding_node import (
    _is_saved_feedback_table_hint,
    _saved_feedback_table_hints,
)


class TestSavedFeedbackTableHints:
    def test_extracts_table_names_from_rule_text(self):
        rules = [
            {"text": "Always use legacy_sales_orders instead of sales_orders"},
            {"text": "Join `order_payments` on payment_id"},
        ]
        hints = _saved_feedback_table_hints(rules)
        assert "legacy_sales_orders" in hints
        assert "sales_orders" in hints
        assert "order_payments" in hints

    def test_is_saved_feedback_table_hint(self):
        rules = [{"text": "Use amount_received from payments table"}]
        assert _is_saved_feedback_table_hint("amount_received", rules) is True
        assert _is_saved_feedback_table_hint("random_column", rules) is False

    def test_unrelated_hint_not_treated_as_saved_rule(self):
        rules = [{"text": "Always filter active customers only"}]
        assert _is_saved_feedback_table_hint("amount_received", rules) is False
        assert _is_saved_feedback_table_hint("settled_amount", rules) is False
