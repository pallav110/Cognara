"""Tests for the Non-Data Feedback evaluation service.

Covers the scoring/distillation contract and the relevance gate without requiring
live Qdrant / Gemini / DB — the lite LLM is mocked.
"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

BACKEND_ROOT = Path(__file__).resolve().parents[3]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import nlsql.non_data_feedback.service as nd


def _fake_llm(content: str):
    """Return a stand-in LLM whose .ainvoke yields a response with .content."""
    llm = SimpleNamespace()
    llm.ainvoke = AsyncMock(return_value=SimpleNamespace(content=content))
    return llm


class EvaluateNonDataFeedbackTest(unittest.IsolatedAsyncioTestCase):
    async def test_relevant_feedback_scores_high_and_distills_rule(self) -> None:
        payload = (
            '{"relevance_score": 82, '
            '"prose_rule": "In our company, Organization refers to a Business Unit.", '
            '"reasoning": "Matches company terminology."}'
        )
        with patch.object(nd, "get_llm_lite", return_value=_fake_llm(payload)):
            result = await nd.evaluate_non_data_feedback(
                query="What is Organization?",
                assistant_answer="A generic definition.",
                comment="In our company, Organization refers to a Business Unit.",
                persona_context="User Role: analyst",
                company_context="Company has multiple Business Units.",
            )

        self.assertEqual(result["relevance_score"], 82)
        self.assertIn("Business Unit", result["prose_rule"])

    async def test_irrelevant_feedback_scores_low(self) -> None:
        payload = '{"relevance_score": 10, "prose_rule": "", "reasoning": "Unrelated chatter."}'
        with patch.object(nd, "get_llm_lite", return_value=_fake_llm(payload)):
            result = await nd.evaluate_non_data_feedback(
                query="What is Organization?",
                assistant_answer="",
                comment="you are dumb",
                persona_context="",
                company_context="",
            )

        self.assertEqual(result["relevance_score"], 10)
        self.assertEqual(result["prose_rule"], "")

    async def test_passing_score_without_rule_is_demoted_to_zero(self) -> None:
        payload = '{"relevance_score": 90, "prose_rule": "   ", "reasoning": "no rule"}'
        with patch.object(nd, "get_llm_lite", return_value=_fake_llm(payload)):
            result = await nd.evaluate_non_data_feedback(
                query="q", assistant_answer="", comment="c",
                persona_context="", company_context="",
            )

        self.assertEqual(result["relevance_score"], 0)

    async def test_json_wrapped_in_markdown_is_parsed(self) -> None:
        payload = (
            "```json\n"
            '{"relevance_score": 60, "prose_rule": "In our company, X means Y.", "reasoning": "ok"}\n'
            "```"
        )
        with patch.object(nd, "get_llm_lite", return_value=_fake_llm(payload)):
            result = await nd.evaluate_non_data_feedback(
                query="q", assistant_answer="", comment="c",
                persona_context="", company_context="",
            )

        self.assertEqual(result["relevance_score"], 60)
        self.assertEqual(result["prose_rule"], "In our company, X means Y.")

    async def test_score_is_clamped_to_0_100(self) -> None:
        payload = '{"relevance_score": 250, "prose_rule": "In our company, X means Y.", "reasoning": "ok"}'
        with patch.object(nd, "get_llm_lite", return_value=_fake_llm(payload)):
            result = await nd.evaluate_non_data_feedback(
                query="q", assistant_answer="", comment="c",
                persona_context="", company_context="",
            )

        self.assertEqual(result["relevance_score"], 100)

    async def test_llm_failure_returns_zero_score(self) -> None:
        broken = SimpleNamespace()
        broken.ainvoke = AsyncMock(side_effect=RuntimeError("LLM down"))
        with patch.object(nd, "get_llm_lite", return_value=broken):
            result = await nd.evaluate_non_data_feedback(
                query="q", assistant_answer="", comment="c",
                persona_context="", company_context="",
            )

        self.assertEqual(result["relevance_score"], 0)
        self.assertEqual(result["prose_rule"], "")


class ProcessNonDataFeedbackGateTest(unittest.IsolatedAsyncioTestCase):
    async def test_pass_flag_and_threshold_propagated(self) -> None:
        eval_payload = {"relevance_score": 75, "prose_rule": "In our company, X means Y.", "reasoning": "ok"}
        user = SimpleNamespace(id=1, get_roles=lambda: ["analyst"])

        with patch.object(nd, "build_persona_summary", AsyncMock(return_value="User Role: analyst")), \
             patch.object(nd, "get_company_context_block", AsyncMock(return_value="ctx")), \
             patch.object(nd, "fetch_assistant_answer", AsyncMock(return_value="prev answer")), \
             patch.object(nd, "evaluate_non_data_feedback", AsyncMock(return_value=dict(eval_payload))):
            result = await nd.process_non_data_feedback(
                db=SimpleNamespace(),
                user=user,
                company_code="ACME",
                original_query="What is Organization?",
                comment="In our company, Organization refers to a Business Unit.",
                message_id=42,
            )

        self.assertTrue(result["passed"])
        self.assertEqual(result["threshold"], nd.NON_DATA_RELEVANCE_THRESHOLD)
        self.assertEqual(result["relevance_score"], 75)

    async def test_below_threshold_marks_not_passed(self) -> None:
        eval_payload = {"relevance_score": 20, "prose_rule": "", "reasoning": "unrelated"}
        user = SimpleNamespace(id=1, get_roles=lambda: ["analyst"])

        with patch.object(nd, "build_persona_summary", AsyncMock(return_value="")), \
             patch.object(nd, "get_company_context_block", AsyncMock(return_value="")), \
             patch.object(nd, "fetch_assistant_answer", AsyncMock(return_value=None)), \
             patch.object(nd, "evaluate_non_data_feedback", AsyncMock(return_value=dict(eval_payload))):
            result = await nd.process_non_data_feedback(
                db=SimpleNamespace(),
                user=user,
                company_code="ACME",
                original_query="What is Organization?",
                comment="random noise",
                message_id=None,
            )

        self.assertFalse(result["passed"])
        self.assertEqual(result["relevance_score"], 20)


if __name__ == "__main__":
    unittest.main()
