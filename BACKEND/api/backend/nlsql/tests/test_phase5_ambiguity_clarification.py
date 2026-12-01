"""Tests for phase5_sql_gen_node's ambiguous_values clarification path — value-grounding
matches with two close, distinct candidates are never auto-corrected by grounding_node;
phase5 must ask the user instead of guessing."""
import pytest
from unittest.mock import AsyncMock, patch

from nlsql.supervisor.phase5_sql_gen import phase5_sql_gen_node, _match_ambiguous_answer


class _FakeChunk:
    def __init__(self, content):
        self.content = content


class _FakeLLM:
    def __init__(self, sql: str, *more: str):
        self._responses = [sql, *more]
        self._index = 0

    def _next(self) -> str:
        sql = self._responses[min(self._index, len(self._responses) - 1)]
        self._index += 1
        return sql

    async def astream(self, messages):
        yield _FakeChunk(self._next())

    async def ainvoke(self, messages):
        return _FakeChunk(self._next())


def _base_state(**overrides):
    state = {
        "query": "city sales for Apple",
        "assembled_context": {"tables": ["orders"]},
        "structured_intent": {"metric": "revenue"},
        "grounded_tables": ["orders"],
        "connection_id": "1",
        "company_code": "co",
        "db_session_id": 42,
        "resolved_values": [],
        "ambiguous_values": [],
    }
    state.update(overrides)
    return state


class TestMatchAmbiguousAnswer:
    def test_exact_value_substring_match(self):
        candidates = [{"value": "Apple Inc"}, {"value": "Apple Juice"}]
        assert _match_ambiguous_answer("I meant Apple Inc", candidates) == "Apple Inc"

    def test_positional_reference(self):
        candidates = [{"value": "Apple Inc"}, {"value": "Apple Juice"}]
        assert _match_ambiguous_answer("the 2nd one", candidates) == "Apple Juice"

    def test_first_ordinal_reference(self):
        candidates = [{"value": "Apple Inc"}, {"value": "Apple Juice"}]
        assert _match_ambiguous_answer("the first one", candidates) == "Apple Inc"

    def test_no_match_returns_none(self):
        candidates = [{"value": "Apple Inc"}, {"value": "Apple Juice"}]
        assert _match_ambiguous_answer("neither, something else entirely", candidates) is None

    def test_empty_answer_returns_none(self):
        assert _match_ambiguous_answer("", [{"value": "Apple Inc"}]) is None


class TestAmbiguousValuesClarification:
    pytestmark = pytest.mark.asyncio

    async def test_asks_clarification_and_applies_chosen_value(self):
        state = _base_state(ambiguous_values=[{
            "table": "orders", "column": "customer_name", "question_value": "Apple",
            "candidates": [{"value": "Apple Inc", "score": 0.8}, {"value": "Apple Juice", "score": 0.78}],
        }])
        llm = _FakeLLM("SELECT * FROM orders WHERE customer_name = 'Apple'")

        with patch("nlsql.supervisor.phase5_sql_gen.get_llm", return_value=llm), \
             patch("nlsql.supervisor.phase5_sql_gen.adispatch_custom_event", new=AsyncMock()), \
             patch("nlsql.supervisor.phase5_sql_gen.log_chat_history_debug"), \
             patch("nlsql.supervisor.phase5_sql_gen.request_clarification",
                   new=AsyncMock(return_value="Apple Inc")) as mock_clarify:
            result = await phase5_sql_gen_node(state)

        mock_clarify.assert_awaited_once()
        assert "customer_name = 'Apple Inc'" in result["generated_sql"]
        assert result["ambiguous_values"] == []
        assert any("Apple Inc" in p["answer"] for p in result["clarification_pairs"])

    async def test_no_clarification_call_when_no_ambiguity(self):
        state = _base_state()
        llm = _FakeLLM("SELECT * FROM orders")

        with patch("nlsql.supervisor.phase5_sql_gen.get_llm", return_value=llm), \
             patch("nlsql.supervisor.phase5_sql_gen.adispatch_custom_event", new=AsyncMock()), \
             patch("nlsql.supervisor.phase5_sql_gen.request_clarification", new=AsyncMock()) as mock_clarify:
            result = await phase5_sql_gen_node(state)

        mock_clarify.assert_not_awaited()
        assert result["generated_sql"] == "SELECT * FROM orders"

    async def test_unresolved_ambiguity_answer_does_not_rewrite_sql(self):
        # Clarification answer doesn't clearly pick a candidate — SQL stays untouched.
        state = _base_state(ambiguous_values=[{
            "table": "orders", "column": "customer_name", "question_value": "Apple",
            "candidates": [{"value": "Apple Inc", "score": 0.8}, {"value": "Apple Juice", "score": 0.78}],
        }])
        llm = _FakeLLM("SELECT * FROM orders WHERE customer_name = 'Apple'")

        with patch("nlsql.supervisor.phase5_sql_gen.get_llm", return_value=llm), \
             patch("nlsql.supervisor.phase5_sql_gen.adispatch_custom_event", new=AsyncMock()), \
             patch("nlsql.supervisor.phase5_sql_gen.log_chat_history_debug"), \
             patch("nlsql.supervisor.phase5_sql_gen.request_clarification",
                   new=AsyncMock(return_value="not sure")):
            result = await phase5_sql_gen_node(state)

        assert "customer_name = 'Apple'" in result["generated_sql"]

    async def test_no_grounded_tables_fails_closed_without_calling_llm(self):
        state = _base_state(grounded_tables=[])
        with patch("nlsql.supervisor.phase5_sql_gen.get_llm") as get_llm, \
             patch("nlsql.supervisor.phase5_sql_gen.adispatch_custom_event", new=AsyncMock()):
            result = await phase5_sql_gen_node(state)

        get_llm.assert_not_called()
        assert result["generated_sql"] == ""
        assert result["validation_errors"] == ["GROUNDING_REQUIRED"]
        assert result["validation_passed"] is False

    async def test_sql_joining_ungrounded_table_is_rejected(self):
        state = _base_state(
            grounded_tables=["customers", "orders"],
            query="slowest delivery by state",
        )
        llm = _FakeLLM(
            "SELECT c.customer_state, s.seller_id "
            "FROM customers c "
            "JOIN orders o ON o.customer_id = c.customer_id "
            "JOIN sellers s ON s.seller_id = o.seller_id"
        )
        with patch("nlsql.supervisor.phase5_sql_gen.get_llm", return_value=llm), \
             patch("nlsql.supervisor.phase5_sql_gen.adispatch_custom_event", new=AsyncMock()):
            result = await phase5_sql_gen_node(state)

        assert result["generated_sql"] == ""
        assert result["validation_passed"] is False
        assert any("SQL_LEAKED_TABLE" in error for error in result["validation_errors"])
        assert "sellers" in result["validation_errors"][0]

    async def test_missing_neighbor_refusal_retries_best_effort_sql(self):
        state = _base_state(
            grounded_tables=["order_items", "products"],
            query="Which product categories are growing the fastest?",
            structured_intent={"metric": "category sales over time"},
        )
        best_effort = (
            "SELECT p.product_category_name, SUM(oi.price) AS revenue "
            "FROM order_items oi JOIN products p ON oi.product_id = p.product_id "
            "GROUP BY p.product_category_name"
        )
        llm = _FakeLLM(
            "UNABLE_TO_GENERATE: required tables orders and translation are not grounded",
            best_effort,
        )
        with patch("nlsql.supervisor.phase5_sql_gen.get_llm", return_value=llm), \
             patch("nlsql.supervisor.phase5_sql_gen.adispatch_custom_event", new=AsyncMock()), \
             patch("nlsql.supervisor.phase5_sql_gen.request_clarification", new=AsyncMock()) as mock_clarify:
            result = await phase5_sql_gen_node(state)

        mock_clarify.assert_not_awaited()
        assert "SUM(oi.price)" in result["generated_sql"]
        assert "product_category_name" in result["generated_sql"]

    async def test_true_unable_still_asks_clarification(self):
        state = _base_state(
            grounded_tables=["customers"],
            query="Which customer states have the slowest average delivery times?",
            structured_intent={"metric": "average delivery time"},
        )
        unable = "UNABLE_TO_GENERATE: no delivery date columns on grounded tables"
        llm = _FakeLLM(unable, unable, unable)
        with patch("nlsql.supervisor.phase5_sql_gen.get_llm", return_value=llm), \
             patch("nlsql.supervisor.phase5_sql_gen.adispatch_custom_event", new=AsyncMock()), \
             patch("nlsql.supervisor.phase5_sql_gen.log_chat_history_debug"), \
             patch("nlsql.supervisor.phase5_sql_gen.refresh_intent_after_clarification",
                   new=AsyncMock(return_value={})), \
             patch("nlsql.supervisor.phase5_sql_gen.request_clarification",
                   new=AsyncMock(return_value="use orders")) as mock_clarify:
            result = await phase5_sql_gen_node(state)

        mock_clarify.assert_awaited_once()
        assert result["generated_sql"].startswith("UNABLE_TO_GENERATE")


class TestSqlGenPromptOverRefuse:
    def test_missing_neighbor_is_not_a_refusal(self):
        from nlsql.prompts_v2 import SQL_GEN_SYSTEM_PROMPT

        assert "emit UNABLE_TO_GENERATE" not in SQL_GEN_SYSTEM_PROMPT
        assert "missing neighbor is not a reason to refuse" in SQL_GEN_SYSTEM_PROMPT.lower()

    def test_unbound_slot_instructions_require_live_column_choice(self):
        from nlsql.prompts_v2 import SQL_GEN_SYSTEM_PROMPT

        assert "UNBOUND REQUIREMENT HINTS" in SQL_GEN_SYSTEM_PROMPT
        assert "request-to-column mapping task" in SQL_GEN_SYSTEM_PROMPT
        assert "BOUND REQUIREMENT SLOTS" in SQL_GEN_SYSTEM_PROMPT
        assert "ENGINE/DIALECT TOKENS" in SQL_GEN_SYSTEM_PROMPT


def test_unproved_join_does_not_grow_leaked_tables():
    from nlsql.supervisor.phase5_sql_gen import _grow_leaked_tables

    state = {
        "commitment_status": "unproved_join",
        "join_planning_failed": True,
        "schema_catalog": {
            "identity": {"company_code": "co", "connection_id": 1},
            "tables": {},
        },
        "grounded_tables": ["products", "oim_job_items"],
    }
    assert _grow_leaked_tables(state, ["orders"]) is None
