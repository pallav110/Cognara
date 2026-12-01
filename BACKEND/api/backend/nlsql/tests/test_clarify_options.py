"""Tests for structured commitment clarify option ids and matching."""
from nlsql.commitment.clarify_options import (
    clarify_option_id,
    commitment_clarification_signature,
    enrich_clarify_option,
    match_resolved_option,
)
from nlsql.supervisor.clarification import match_choice_answer


REVENUE_OPTIONS = [
    {
        "option_id": "metric:revenue::order_items.price",
        "slot_id": "metric:revenue",
        "table": "order_items",
        "column": "price",
        "bind": "",
    },
    {
        "option_id": "metric:revenue::order_payments.payment_value",
        "slot_id": "metric:revenue",
        "table": "order_payments",
        "column": "payment_value",
        "bind": "",
    },
]


class TestClarifyOptionId:
    def test_builds_slot_table_column_id(self):
        assert (
            clarify_option_id("metric:revenue", "order_items", "price")
            == "metric:revenue::order_items.price"
        )

    def test_enrich_adds_missing_option_id(self):
        enriched = enrich_clarify_option(
            {
                "slot_id": "metric:revenue",
                "table": "order_items",
                "column": "price",
                "bind": "",
            }
        )
        assert enriched["option_id"] == "metric:revenue::order_items.price"


class TestMatchChoiceAnswerStructured:
    def test_accepts_option_id_dict(self):
        chosen = match_choice_answer(
            {"option_id": "metric:revenue::order_items.price"},
            REVENUE_OPTIONS,
        )
        assert chosen is not None
        assert chosen["table"] == "order_items"

    def test_accepts_option_id_string(self):
        chosen = match_choice_answer(
            "metric:revenue::order_items.price",
            REVENUE_OPTIONS,
        )
        assert chosen is not None
        assert chosen["column"] == "price"

    def test_accepts_full_option_dict(self):
        chosen = match_choice_answer(REVENUE_OPTIONS[0], REVENUE_OPTIONS)
        assert chosen is not None
        assert chosen["table"] == "order_items"

    def test_python_dict_string_is_malformed(self):
        malformed = (
            "{'table': 'order_items', 'column': 'price', "
            "'bind': '', 'slot_id': 'metric:revenue'}"
        )
        assert match_choice_answer(malformed, REVENUE_OPTIONS) is None


class TestResolvedOptionMatching:
    def test_match_resolved_option_by_option_id(self):
        resolved = {
            "metric:revenue": {
                "option_id": "metric:revenue::order_payments.payment_value",
                "table": "order_payments",
                "column": "payment_value",
            }
        }
        chosen = match_resolved_option(REVENUE_OPTIONS, resolved)
        assert chosen is not None
        assert chosen["table"] == "order_payments"

    def test_signature_is_stable(self):
        sig = commitment_clarification_signature("metric:revenue", REVENUE_OPTIONS)
        assert sig == (
            "metric:revenue",
            (
                "metric:revenue::order_items.price",
                "metric:revenue::order_payments.payment_value",
            ),
        )
