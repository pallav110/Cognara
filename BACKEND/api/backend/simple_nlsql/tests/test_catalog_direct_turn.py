"""Catalog-direct non-data routing (issue 1)."""

from __future__ import annotations

import pytest

from simple_nlsql.catalog_direct.turn_context import CatalogTurnContext
from simple_nlsql.catalog_direct.turn_router import (
    _classify_non_data_kind,
    is_catalog_non_data_question,
    try_resolve_non_data_turn,
)


def test_help_typo_classified_as_conversational():
    assert _classify_non_data_kind("what can you help m with") == "conversational"


def test_capabilities_classified():
    assert _classify_non_data_kind("what can you help me with") == "conversational"
    assert _classify_non_data_kind("what can you do") == "conversational"


def test_informational_tables_question():
    assert _classify_non_data_kind("what tables do you have access to") == "informational"


def test_data_question_not_classified():
    assert _classify_non_data_kind("which customers placed the most orders") is None


def test_current_time_classified():
    assert _classify_non_data_kind("what is current time") == "time_date"


def test_in_china_followup_is_non_data_with_time_history():
    from simple_nlsql.catalog_direct.time_resolve import is_catalog_time_question

    hist = "user: what is the current time\nassistant: Today is September 28..."
    assert is_catalog_time_question("in china", hist)
    assert is_catalog_non_data_question("in china", hist)


def test_identity_classified():
    assert _classify_non_data_kind("who am i and who built you") == "conversational"
    assert _classify_non_data_kind("who are you") == "conversational"


@pytest.mark.asyncio
async def test_identity_answer_uses_varied_llm(monkeypatch):
    ctx = CatalogTurnContext(
        question="who built you",
        connection_label="whatsyoura-uat",
        scope_names=[],
        kb_context_text="",
        user_name="Super_Eval",
        company_code="ALPHA",
        user_tz="",
        user_localtime="",
        chat_history_snippet="assistant: I was built by the Proactive AI team.",
        engine="mongodb",
    )

    async def _fake_llm(system: str, user: str, _fallback: str) -> str:
        assert "stock one-liners" in system or "Proactive AI" in system
        assert "STYLE HINT" in user
        assert "Variation id" in user
        return "Proactive AI built me — I'm Ally, here for your data questions."

    monkeypatch.setattr(
        "simple_nlsql.catalog_direct.turn_router._llm_answer_varied",
        _fake_llm,
    )
    result = await try_resolve_non_data_turn(ctx)
    assert result is not None
    assert "Ally" in result.text


def test_capability_questions_flag_non_data():
    assert is_catalog_non_data_question("what can you do")
    assert is_catalog_non_data_question("what can you help m with")


@pytest.mark.asyncio
async def test_capability_answer_uses_llm(monkeypatch):
    ctx = CatalogTurnContext(
        question="what can you help m with",
        connection_label="whatsyoura-uat",
        scope_names=["chat_messages", "chat_rooms"],
        kb_context_text="",
        user_name="Super_Eval",
        company_code="ALPHA",
        user_tz="",
        user_localtime="",
        chat_history_snippet="",
        engine="mongodb",
    )

    async def _fake_llm(_system: str, _user: str, _fallback: str) -> str:
        assert "SPOTLIGHT NAMES" in _user
        assert "STYLE HINT" in _user
        return "Natural LLM reply about chat_messages and chat_rooms."

    monkeypatch.setattr(
        "simple_nlsql.catalog_direct.turn_router._llm_answer_varied",
        _fake_llm,
    )
    result = await try_resolve_non_data_turn(ctx)
    assert result is not None
    assert result.kind == "conversational"
    assert "chat_messages" in result.text
