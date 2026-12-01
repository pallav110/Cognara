"""Resume of solver clarify: map the answer to an option and re-open commitment."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from nlsql.commitment.clarify_options import clarify_option_id
from nlsql.supervisor.clarification import is_malformed_commitment_answer, match_choice_answer
from nlsql.supervisor.conflict_interrupt import (
    _grounding_resolution_signature,
    _parse_grounding_resolution,
    conflict_interrupt_node,
)


CITY_OPTIONS = [
    {
        "option_id": clarify_option_id("dimension:city", "customers", "city", "on_subject"),
        "table": "customers",
        "column": "city",
        "bind": "on_subject",
        "slot_id": "dimension:city",
    },
    {
        "option_id": clarify_option_id("dimension:city", "sellers", "city", "on_subject"),
        "table": "sellers",
        "column": "city",
        "bind": "on_subject",
        "slot_id": "dimension:city",
    },
]


def _choice_state(**overrides):
    state = {
        "hints": {"table_hints": [], "column_hints": [], "exclude_tables": []},
        "grounding_conflict": {
            "entity": "all",
            "hint_table": None,
            "semantic_table": None,
        },
        "commitment_choice": {
            "slot_id": "dimension:city",
            "options": CITY_OPTIONS,
        },
        "grounding_failure": {
            "code": "MULTIPLE_VALID_INTERPRETATIONS",
            "message": (
                "I found more than one valid way to interpret this question. "
                "Please choose the intended business meaning."
            ),
            "details": {"options": CITY_OPTIONS},
        },
        "resolved_commitments": {},
        "query": "orders by city",
        "structured_intent": {},
        "session_goal": "",
    }
    state.update(overrides)
    return state


class TestMatchChoiceAnswer:
    def test_match_qualified_column(self):
        chosen = match_choice_answer("customers.city", CITY_OPTIONS)
        assert chosen is not None
        assert chosen["table"] == "customers"
        assert chosen["column"] == "city"

    def test_match_option_id(self):
        chosen = match_choice_answer(
            {"option_id": CITY_OPTIONS[0]["option_id"]},
            CITY_OPTIONS,
        )
        assert chosen is not None
        assert chosen["table"] == "customers"

    def test_match_table(self):
        chosen = match_choice_answer("customers", CITY_OPTIONS)
        assert chosen is not None
        assert chosen["table"] == "customers"

    def test_positional(self):
        chosen = match_choice_answer("2", CITY_OPTIONS)
        assert chosen is not None
        assert chosen["table"] == "sellers"

    def test_garbage_returns_none(self):
        assert match_choice_answer("not a table", CITY_OPTIONS) is None

    def test_shared_column_alone_is_not_unique(self):
        assert match_choice_answer("city", CITY_OPTIONS) is None

    def test_python_dict_string_is_malformed(self):
        malformed = (
            "{'table': 'customers', 'column': 'city', "
            "'bind': 'on_subject', 'slot_id': 'dimension:city'}"
        )
        assert is_malformed_commitment_answer(malformed)
        assert match_choice_answer(malformed, CITY_OPTIONS) is None

    def test_dict_string_with_digit_is_not_scraped_as_ordinal(self):
        malformed = "{'answers': [{'answer': 'tier 2 stuff'}]}"
        assert match_choice_answer(malformed, CITY_OPTIONS) is None

    def test_match_through_answers_envelope(self):
        chosen = match_choice_answer(
            {"answers": [{"answer": "sellers"}]},
            CITY_OPTIONS,
        )
        assert chosen is not None
        assert chosen["table"] == "sellers"

    def test_positional_through_answers_envelope(self):
        chosen = match_choice_answer({"answers": [{"answer": "1"}]}, CITY_OPTIONS)
        assert chosen is not None
        assert chosen["table"] == "customers"

    def test_answers_envelope_is_not_malformed(self):
        assert not is_malformed_commitment_answer({"answers": [{"answer": "sellers"}]})

    def test_spaced_table_label_matches_underscored_table(self):
        options = [
            {
                "option_id": clarify_option_id("metric:count", "orders", "order_id"),
                "table": "orders",
                "column": "order_id",
                "bind": "",
                "slot_id": "metric:count",
            },
            {
                "option_id": clarify_option_id("metric:count", "order_items", "order_id"),
                "table": "order_items",
                "column": "order_id",
                "bind": "",
                "slot_id": "metric:count",
            },
        ]
        chosen = match_choice_answer({"answers": [{"answer": "order items"}]}, options)
        assert chosen is not None
        assert chosen["table"] == "order_items"

    def test_json_string_envelope_matches_option(self):
        options = [
            {
                "option_id": clarify_option_id("metric:count", "order_items", "order_id"),
                "table": "order_items",
                "column": "order_id",
                "bind": "",
                "slot_id": "metric:count",
            },
        ]
        chosen = match_choice_answer('{"answers":[{"answer":"order_items"}]}', options)
        assert chosen is not None
        assert chosen["table"] == "order_items"


class TestCommitmentInterrupt:
    pytestmark = pytest.mark.asyncio

    async def _resume(self, answer, state=None):
        with patch(
            "nlsql.supervisor.conflict_interrupt.interrupt",
            return_value=answer,
        ), patch(
            "nlsql.supervisor.conflict_interrupt.adispatch_custom_event",
            new=AsyncMock(),
        ):
            return await conflict_interrupt_node(state or _choice_state())

    async def test_resume_table_writes_hints_and_clears_conflict(self):
        out = await self._resume("customers")
        assert "customers" in out["hints"]["table_hints"]
        assert "city" in out["hints"]["column_hints"]
        assert "sellers" not in out["hints"]["table_hints"]
        assert out["grounding_conflict"] is None
        assert out["commitment_choice"] is None
        assert out["grounding_failure"] is None
        assert out["resolved_commitments"]["dimension:city"]["table"] == "customers"

    async def test_resume_option_id_writes_resolved_commitment(self):
        out = await self._resume({"option_id": CITY_OPTIONS[0]["option_id"]})
        assert out["resolved_commitments"]["dimension:city"]["option_id"] == CITY_OPTIONS[0]["option_id"]
        assert "customers" in out["hints"]["table_hints"]

    async def test_resume_qualified_column_writes_same_hints(self):
        out = await self._resume("customers.city")
        assert "customers" in out["hints"]["table_hints"]
        assert "city" in out["hints"]["column_hints"]
        assert "sellers" not in out["hints"]["table_hints"]
        assert out["grounding_conflict"] is None
        assert out["commitment_choice"] is None

    async def test_resume_answers_envelope_binds_choice(self):
        out = await self._resume({"answers": [{"answer": "sellers"}]})
        assert "sellers" in out["hints"]["table_hints"]
        assert "customers" not in out["hints"]["table_hints"]
        assert out["grounding_conflict"] is None
        assert out["commitment_choice"] is None
        assert out["grounding_failure"] is None
        assert out["resolved_commitments"]["dimension:city"]["table"] == "sellers"

    async def test_resume_json_string_envelope_binds_choice(self):
        out = await self._resume('{"answers":[{"answer":"sellers"}]}')
        assert "sellers" in out["hints"]["table_hints"]
        assert "customers" not in out["hints"]["table_hints"]
        assert out["grounding_conflict"] is None
        assert out["commitment_choice"] is None
        assert out["grounding_failure"] is None
        assert out["resolved_commitments"]["dimension:city"]["table"] == "sellers"

    async def test_resume_garbage_does_not_hallucinate_hint(self):
        out = await self._resume("not a table")
        assert out["hints"]["table_hints"] == []
        assert out["hints"]["column_hints"] == []
        assert "not a table" not in out["hints"]["table_hints"]
        assert out["grounding_conflict"]["entity"] == "all"
        assert out["commitment_choice"]["options"]
        assert out["commitment_choice"]["slot_id"] == "dimension:city"

    async def test_malformed_choice_does_not_repeat_silently(self):
        malformed = (
            "{'table': 'customers', 'column': 'city', "
            "'bind': 'on_subject', 'slot_id': 'dimension:city'}"
        )
        out = await self._resume(malformed)
        assert out["grounding_failure"]["code"] == "MALFORMED_COMMITMENT_ANSWER"
        assert out["commitment_choice"] is None
        assert out["grounding_conflict"] is None

    async def test_repeated_interrupt_after_resolution_fails_fast(self):
        state = _choice_state(
            resolved_commitments={
                "dimension:city": {
                    "option_id": "wrong::id",
                    "table": "nowhere",
                    "column": "missing",
                }
            }
        )
        out = await self._resume("customers", state=state)
        assert out["grounding_failure"]["code"] == "REPEATED_COMMITMENT_INTERRUPT"
        assert out["commitment_choice"] is None

    async def test_resume_positional_selects_second_option(self):
        out = await self._resume("2")
        assert "sellers" in out["hints"]["table_hints"]
        assert "city" in out["hints"]["column_hints"]
        assert "customers" not in out["hints"]["table_hints"]
        assert out["grounding_conflict"] is None
        assert out["commitment_choice"] is None

    async def test_schema_choice_does_not_refresh_intent(self):
        with patch(
            "nlsql.supervisor.conflict_interrupt.interrupt",
            return_value={"option_id": CITY_OPTIONS[0]["option_id"]},
        ), patch(
            "nlsql.supervisor.conflict_interrupt.adispatch_custom_event",
            new=AsyncMock(),
        ), patch(
            "nlsql.supervisor.conflict_interrupt.refresh_intent_after_clarification",
            new=AsyncMock(),
        ) as refresh_mock:
            out = await conflict_interrupt_node(_choice_state())
        refresh_mock.assert_not_called()
        assert "resolved_commitments" in out


class TestGroundingResolutionParse:
    def test_parse_structured_payload(self):
        payload = {
            "type": "grounding_resolution",
            "required_tables": ["orders", "order_items"],
        }
        parsed = _parse_grounding_resolution(payload)
        assert parsed is not None
        assert parsed["required_tables"] == ["orders", "order_items"]

    def test_signature_is_stable(self):
        sig = _grounding_resolution_signature(
            "JOIN_PATH_NOT_FOUND",
            ["order_items", "orders"],
        )
        assert sig == ("JOIN_PATH_NOT_FOUND", ("order_items", "orders"))


class TestGroundingResolutionInterrupt:
    pytestmark = pytest.mark.asyncio

    async def _resume(self, answer, state=None):
        base = {
            "hints": {"table_hints": [], "column_hints": [], "exclude_tables": []},
            "grounding_conflict": {
                "entity": "all",
                "hint_table": None,
                "semantic_table": None,
            },
            "grounding_failure": {
                "code": "JOIN_PATH_NOT_FOUND",
                "message": "I found the required data, but I could not prove a safe relationship between the selected tables.",
            },
            "grounding_resolution": {},
            "query": "categories with ratings",
            "structured_intent": {},
            "session_goal": "",
        }
        base.update(state or {})
        with patch(
            "nlsql.supervisor.conflict_interrupt.interrupt",
            return_value=answer,
        ), patch(
            "nlsql.supervisor.conflict_interrupt.adispatch_custom_event",
            new=AsyncMock(),
        ):
            return await conflict_interrupt_node(base)

    async def test_structured_resolution_adds_table_hints(self):
        answer = {
            "type": "grounding_resolution",
            "required_tables": ["products", "order_items", "orders", "order_reviews"],
        }
        out = await self._resume(answer)
        assert "orders" in out["hints"]["table_hints"]
        assert out["grounding_failure"] is None
        assert out["grounding_resolution"]["required_tables"] == answer["required_tables"]

    async def test_answers_envelope_with_spaced_table_resolves_hint(self):
        with patch(
            "nlsql.supervisor.conflict_interrupt.refresh_intent_after_clarification",
            new=AsyncMock(return_value={}),
        ):
            out = await self._resume(
                {"answers": [{"answer": "order items"}]},
                state={
                    "grounding_failure": {
                        "code": "TABLE_NOT_FOUND",
                        "message": "which table?",
                    },
                    "available_tables": ["orders", "order_items", "order_payments"],
                },
            )
        assert out["hints"]["table_hints"] == ["order_items"]
        assert out["grounding_failure"] is None
        assert out["grounding_conflict"] is None
        assert out["grounding_resolution"]["raw_answer"] == "order_items"

    async def test_repeated_resolution_fails_fast(self):
        answer = {
            "type": "grounding_resolution",
            "required_tables": ["order_items", "order_reviews"],
        }
        state = {
            "grounding_resolution": {
                "failure_code": "JOIN_PATH_NOT_FOUND",
                "required_tables": ["order_items", "order_reviews"],
            }
        }
        out = await self._resume(answer, state=state)
        assert out["grounding_failure"]["code"] == "UNRESOLVED_JOIN_PATH"
        assert out["grounding_failure"]["retryable"] is False

    async def test_exclusive_prior_fails_before_asking(self):
        interrupt = MagicMock()
        with patch(
            "nlsql.supervisor.conflict_interrupt.interrupt",
            interrupt,
        ), patch(
            "nlsql.supervisor.conflict_interrupt.adispatch_custom_event",
            new=AsyncMock(),
        ):
            out = await conflict_interrupt_node({
                "hints": {"table_hints": [], "column_hints": [], "exclude_tables": []},
                "grounding_conflict": {
                    "entity": "all",
                    "hint_table": None,
                    "semantic_table": None,
                },
                "grounding_failure": {
                    "code": "JOIN_PATH_NOT_FOUND",
                    "message": "safe relationship",
                },
                "grounding_resolution": {
                    "failure_code": "JOIN_PATH_NOT_FOUND",
                    "required_tables": ["order_items", "order_reviews"],
                    "exclusive": True,
                },
                "query": "seller ratings",
                "structured_intent": {},
                "session_goal": "",
            })
        interrupt.assert_not_called()
        assert out["grounding_failure"]["code"] == "UNRESOLVED_JOIN_PATH"
        assert out["final_response"]

    async def test_same_tables_different_failure_code_fails_fast(self):
        answer = {
            "type": "grounding_resolution",
            "required_tables": ["order_items", "order_reviews"],
        }
        out = await self._resume(
            answer,
            state={
                "grounding_failure": {
                    "code": "INSUFFICIENT_SEMANTIC_EVIDENCE",
                    "message": "not enough evidence",
                },
                "grounding_resolution": {
                    "failure_code": "JOIN_PATH_NOT_FOUND",
                    "required_tables": ["order_items", "order_reviews"],
                },
            },
        )
        assert out["grounding_failure"]["code"] == "UNRESOLVED_JOIN_PATH"

    async def test_metric_resolution_binds_column_hints(self):
        out = await self._resume(
            {
                "type": "metric_resolution",
                "bindings": [
                    {"table": "order_items", "column": "price"},
                    {"table": "order_reviews", "column": "review_score"},
                ],
            },
            state={
                "grounding_failure": {
                    "code": "AMBIGUOUS_METRIC",
                    "message": "which measure",
                    "details": {
                        "uncovered_slot_ids": [
                            "metric:revenue",
                            "metric:poor_ratings",
                        ],
                    },
                },
            },
        )
        assert out["grounding_failure"] is None
        assert "order_items" in out["hints"]["table_hints"]
        assert "review_score" in out["hints"]["column_hints"]
        assert out["resolved_commitments"]["metric:revenue"]["column"] == "price"
        assert out["resolved_commitments"]["metric:poor_ratings"]["column"] == "review_score"
