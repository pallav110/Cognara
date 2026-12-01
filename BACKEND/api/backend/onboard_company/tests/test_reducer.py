"""Tests for the Reduce phase.

reduce_glossary is pure dedup/merge logic — no LLM involved, tested directly.
reduce_profile calls get_llm_lite(), so the LLM is stubbed.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from onboard_company.pipeline import reducer


def test_reduce_glossary_dedups_by_normalized_term():
    candidates = [
        {"term": "MRR", "definition": "Monthly recurring revenue.", "source": "a.com"},
        {"term": "mrr", "definition": "MRR.", "source": "b.com"},
    ]
    result = reducer.reduce_glossary(candidates)
    assert len(result) == 1
    assert result[0]["term"] == "MRR"


def test_reduce_glossary_keeps_most_specific_definition():
    candidates = [
        {"term": "MRR", "definition": "MRR.", "source": "a.com"},
        {"term": "MRR", "definition": "Monthly recurring revenue, billed subscriptions only.", "source": "b.com"},
    ]
    result = reducer.reduce_glossary(candidates)
    assert result[0]["definition"] == "Monthly recurring revenue, billed subscriptions only."
    assert result[0]["source"] == "b.com"


def test_reduce_glossary_unions_aliases_and_hints():
    candidates = [
        {
            "term": "MRR",
            "definition": "Monthly recurring revenue.",
            "aliases": ["Recurring Revenue"],
            "mentioned_table_hint": "",
            "mentioned_column_hints": [],
        },
        {
            "term": "MRR",
            "definition": "MRR is billed revenue.",
            "aliases": ["MRR", "Recurring Revenue"],
            "mentioned_table_hint": "subscriptions",
            "mentioned_column_hints": ["subscriptions.amount"],
        },
    ]
    result = reducer.reduce_glossary(candidates)
    assert result[0]["aliases"] == ["Recurring Revenue", "MRR"]
    assert result[0]["mentioned_table_hint"] == "subscriptions"
    assert result[0]["mentioned_column_hints"] == ["subscriptions.amount"]


def test_reduce_glossary_skips_candidates_without_term():
    candidates = [{"term": "", "definition": "no term"}]
    assert reducer.reduce_glossary(candidates) == []


def test_reduce_glossary_empty_input():
    assert reducer.reduce_glossary([]) == []


@pytest.mark.asyncio
async def test_reduce_profile_empty_facts_skips_llm_call():
    with patch.object(reducer, "get_llm_lite") as mock_get_llm:
        result = await reducer.reduce_profile([])
    assert result == ""
    mock_get_llm.assert_not_called()


@pytest.mark.asyncio
async def test_reduce_profile_returns_llm_content():
    llm_mock = MagicMock()
    llm_mock.ainvoke = AsyncMock(return_value=MagicMock(content="Acme Corp sells widgets."))
    with patch.object(reducer, "get_llm_lite", return_value=llm_mock):
        result = await reducer.reduce_profile(["Acme Corp sells widgets to retailers."])
    assert result == "Acme Corp sells widgets."


@pytest.mark.asyncio
async def test_reduce_profile_returns_empty_string_on_llm_failure():
    llm_mock = MagicMock()
    llm_mock.ainvoke = AsyncMock(side_effect=RuntimeError("boom"))
    with patch.object(reducer, "get_llm_lite", return_value=llm_mock):
        result = await reducer.reduce_profile(["some fact"])
    assert result == ""
