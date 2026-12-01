"""Tests for approved feedback instruction retrieval + injection.

Retrieval helpers are tested against the package module; the prompt-injection
behavior is tested against the company-info responder that consumes them.
"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

BACKEND_ROOT = Path(__file__).resolve().parents[3]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import nlsql.non_data_feedback.retrieval as retrieval
from nlsql.agent_core.nodes import company_info_responder as cir


class FormatApprovedKnowledgeBlockTest(unittest.TestCase):
    def test_formats_numbered_rules(self) -> None:
        instructions = [
            {
                "rule_text": "In our company, Organization refers to a Business Unit.",
                "source_question": "What is Organization?",
                "score": 0.82,
            }
        ]
        block = retrieval.format_approved_knowledge_block(instructions)
        self.assertIn("ABSOLUTE OVERRIDE", block)
        self.assertIn("Business Unit", block)
        self.assertIn("What is Organization?", block)

    def test_empty_when_no_rule_text(self) -> None:
        self.assertEqual(retrieval.format_approved_knowledge_block([{"rule_text": ""}]), "")


class ParseConnectionIdTest(unittest.TestCase):
    def test_parses_str_and_int_and_none(self) -> None:
        self.assertEqual(retrieval.parse_connection_id("42"), 42)
        self.assertEqual(retrieval.parse_connection_id(7), 7)
        self.assertIsNone(retrieval.parse_connection_id(None))
        self.assertIsNone(retrieval.parse_connection_id("not-an-int"))


class FetchApprovedCompanyKnowledgeTest(unittest.IsolatedAsyncioTestCase):
    async def test_returns_instructions_on_success(self) -> None:
        fake = [{"rule_text": "Rule A", "source_question": "Q", "score": 0.9}]
        mock_adapter = MagicMock()
        mock_adapter.get_feedback_instructions = AsyncMock(return_value=fake)
        with patch("nlsql.agent_core.kb_adapter.KBAdapter", return_value=mock_adapter):
            results = await retrieval.fetch_approved_company_knowledge(
                query="What is Organization?",
                company_code="ACME",
                connection_id=7,
            )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["rule_text"], "Rule A")

    async def test_returns_empty_on_failure(self) -> None:
        mock_adapter = MagicMock()
        mock_adapter.get_feedback_instructions = AsyncMock(side_effect=RuntimeError("qdrant down"))
        with patch("nlsql.agent_core.kb_adapter.KBAdapter", return_value=mock_adapter):
            results = await retrieval.fetch_approved_company_knowledge(
                query="What is Organization?",
                company_code="ACME",
            )
        self.assertEqual(results, [])


class GenerateCompanyInfoResponseTest(unittest.IsolatedAsyncioTestCase):
    async def test_injects_approved_rules_into_llm_prompt(self) -> None:
        instructions = [
            {
                "rule_text": "In our company, Organization refers to a Business Unit.",
                "source_question": "What is Organization?",
                "score": 0.85,
            }
        ]
        fake_llm = SimpleNamespace()
        captured: dict = {}

        async def _ainvoke(messages):
            captured["messages"] = messages
            return SimpleNamespace(content="Organization means Business Unit here.")

        fake_llm.ainvoke = _ainvoke

        mock_config = SimpleNamespace(
            title="ACME Corp",
            general_prompt="We do procurement.",
            technical_prompt="",
        )
        mock_profile = SimpleNamespace(organization_description="Global buyer.")

        mock_db = MagicMock()
        mock_db.execute = AsyncMock(
            side_effect=[
                SimpleNamespace(scalar_one_or_none=lambda: mock_config),
                SimpleNamespace(scalar_one_or_none=lambda: mock_profile),
            ]
        )

        with patch.object(
            cir, "_fetch_approved_company_knowledge", AsyncMock(return_value=instructions)
        ), patch.object(cir, "get_llm_lite", return_value=fake_llm):
            answer = await cir.generate_company_info_response(
                mock_db,
                company_code="ACME",
                query="What is Organization?",
                connection_id="42",
            )

        self.assertIn("Business Unit", answer)
        user_msg = captured["messages"][1]["content"]
        self.assertIn("Approved Company Knowledge", user_msg)
        self.assertIn("Business Unit", user_msg)

    async def test_works_when_no_instructions(self) -> None:
        fake_llm = SimpleNamespace()
        fake_llm.ainvoke = AsyncMock(return_value=SimpleNamespace(content="ACME does procurement."))

        mock_config = SimpleNamespace(
            title="ACME Corp",
            general_prompt="We do procurement.",
            technical_prompt="",
        )
        mock_profile = SimpleNamespace(organization_description="")

        mock_db = MagicMock()
        mock_db.execute = AsyncMock(
            side_effect=[
                SimpleNamespace(scalar_one_or_none=lambda: mock_config),
                SimpleNamespace(scalar_one_or_none=lambda: mock_profile),
            ]
        )

        with patch.object(
            cir, "_fetch_approved_company_knowledge", AsyncMock(return_value=[])
        ), patch.object(cir, "get_llm_lite", return_value=fake_llm):
            answer = await cir.generate_company_info_response(
                mock_db,
                company_code="ACME",
                query="What does ACME do?",
            )

        self.assertIn("procurement", answer.lower())

    async def test_injects_onboarded_profile_and_facts_into_llm_prompt(self) -> None:
        captured: dict = {}

        async def _ainvoke(messages):
            captured["messages"] = messages
            return SimpleNamespace(content="ACME builds widgets and sells to retailers.")

        fake_llm = SimpleNamespace(ainvoke=_ainvoke)

        mock_config = SimpleNamespace(title="ACME Corp", general_prompt="", technical_prompt="")
        mock_profile = SimpleNamespace(organization_description="")

        mock_db = MagicMock()
        mock_db.execute = AsyncMock(
            side_effect=[
                SimpleNamespace(scalar_one_or_none=lambda: mock_config),
                SimpleNamespace(scalar_one_or_none=lambda: mock_profile),
            ]
        )

        with patch.object(
            cir, "_fetch_approved_company_knowledge", AsyncMock(return_value=[])
        ), patch.object(cir, "get_llm_lite", return_value=fake_llm), patch.object(
            cir, "get_company_profile", AsyncMock(return_value="ACME builds widgets for retailers.")
        ), patch.object(
            cir, "get_company_facts", AsyncMock(return_value=["Founded in 2010.", "HQ in Austin, TX."])
        ):
            answer = await cir.generate_company_info_response(
                mock_db,
                company_code="ACME",
                query="Tell me about this organization",
            )

        self.assertIn("widgets", answer.lower())
        user_msg = captured["messages"][1]["content"]
        self.assertIn("Company Profile (onboarded)", user_msg)
        self.assertIn("ACME builds widgets for retailers.", user_msg)
        self.assertIn("Company Facts (onboarded)", user_msg)
        self.assertIn("Founded in 2010.", user_msg)

    async def test_onboarded_profile_used_as_fallback_when_llm_fails(self) -> None:
        mock_config = SimpleNamespace(title="ACME Corp", general_prompt="", technical_prompt="")
        mock_profile = SimpleNamespace(organization_description="")

        mock_db = MagicMock()
        mock_db.execute = AsyncMock(
            side_effect=[
                SimpleNamespace(scalar_one_or_none=lambda: mock_config),
                SimpleNamespace(scalar_one_or_none=lambda: mock_profile),
            ]
        )

        fake_llm = SimpleNamespace(ainvoke=AsyncMock(side_effect=RuntimeError("LLM down")))

        with patch.object(
            cir, "_fetch_approved_company_knowledge", AsyncMock(return_value=[])
        ), patch.object(cir, "get_llm_lite", return_value=fake_llm), patch.object(
            cir, "get_company_profile", AsyncMock(return_value="ACME builds widgets for retailers.")
        ), patch.object(
            cir, "get_company_facts", AsyncMock(return_value=[])
        ):
            answer = await cir.generate_company_info_response(
                mock_db,
                company_code="ACME",
                query="Tell me about this organization",
            )

        self.assertEqual(answer, "ACME builds widgets for retailers.")


if __name__ == "__main__":
    unittest.main()
