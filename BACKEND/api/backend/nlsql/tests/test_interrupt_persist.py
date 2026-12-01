"""Interrupt question persistence helpers — no DB, no LLM."""
from types import SimpleNamespace

from nlsql.agent_core.memory import (
    interrupt_payload_richness,
    interrupt_question_text,
    is_duplicate_user_turn,
)


class TestInterruptQuestionText:
    def test_prefers_structured_questions_over_generic_field(self):
        payload = {
            "type": "clarification",
            "question": "I need a bit more information to continue.",
            "questions": [
                {"question_id": "q1", "question_text": "Which metric should I use?"},
            ],
        }
        assert interrupt_question_text(payload) == "Which metric should I use?"

    def test_joins_multiple_planner_questions(self):
        payload = {
            "clarification_questions": ["Gross or net?", "Which region?"],
        }
        assert interrupt_question_text(payload) == "1. Gross or net?\n2. Which region?"

    def test_falls_back_to_question_field(self):
        payload = {"type": "clarification", "question": "What date range?"}
        assert interrupt_question_text(payload) == "What date range?"

    def test_skips_placeholder_question_text(self):
        payload = {
            "question": "none",
            "questions": [{"question_text": "n/a"}, {"question_text": "Open or closed?"}],
        }
        assert interrupt_question_text(payload) == "Open or closed?"

    def test_fallback_when_payload_empty(self):
        assert interrupt_question_text({}, "Could you clarify?") == "Could you clarify?"
        assert interrupt_question_text(None, "Could you clarify?") == "Could you clarify?"

    def test_dedupes_repeated_questions(self):
        payload = {
            "questions": ["Which table?", "Which table?"],
            "clarification_questions": ["Which table?"],
        }
        assert interrupt_question_text(payload) == "Which table?"


class TestInterruptPayloadRichness:
    def test_full_card_outranks_stub(self):
        stub = {"type": "plan_clarification", "question": "A few questions before I build your plan"}
        full = {
            "type": "plan_clarification",
            "question": "A few questions before I build your plan",
            "markdown": "- Which jobs?",
            "questions": [{"question_text": "Which jobs?"}],
        }
        assert interrupt_payload_richness(full) > interrupt_payload_richness(stub)

    def test_empty_is_zero(self):
        assert interrupt_payload_richness(None) == 0
        assert interrupt_payload_richness({}) == 0


class TestDuplicateUserTurn:
    def test_skips_consecutive_same_user_text(self):
        last = SimpleNamespace(message_type="user", content="ok")
        assert is_duplicate_user_turn(last, "ok") is True

    def test_allows_same_text_after_bot(self):
        last = SimpleNamespace(message_type="bot", content="You're welcome!")
        assert is_duplicate_user_turn(last, "ok") is False

    def test_allows_different_user_text(self):
        last = SimpleNamespace(message_type="user", content="ok")
        assert is_duplicate_user_turn(last, "skip") is False

    def test_empty_last_is_not_duplicate(self):
        assert is_duplicate_user_turn(None, "ok") is False
