"""Tests for the async retrieval wrappers consumed by nlsql/nlsql.agent_core."""
from unittest.mock import patch

import pytest

from onboard_company.retrieval import company_info_retrieval as retrieval

COMPANY = "test_co_retrieval"


@pytest.mark.asyncio
async def test_get_company_profile_returns_none_when_absent():
    with patch.object(retrieval, "get_single_by_doc_type", return_value=None):
        assert await retrieval.get_company_profile(COMPANY) is None


@pytest.mark.asyncio
async def test_get_company_profile_returns_text():
    with patch.object(retrieval, "get_single_by_doc_type", return_value={"text": "Profile text."}):
        assert await retrieval.get_company_profile(COMPANY) == "Profile text."


@pytest.mark.asyncio
async def test_get_company_facts_extracts_text_field():
    hits = [{"text": "Fact A"}, {"text": "Fact B"}, {"no_text": True}]
    with patch.object(retrieval, "search_by_doc_type", return_value=hits):
        facts = await retrieval.get_company_facts(COMPANY, "query", limit=6)
    assert facts == ["Fact A", "Fact B"]


@pytest.mark.asyncio
async def test_match_glossary_terms_passes_through_hits():
    hits = [{"term": "MRR", "definition": "Monthly Recurring Revenue"}]
    with patch.object(retrieval, "search_by_doc_type", return_value=hits):
        result = await retrieval.match_glossary_terms(COMPANY, "MRR", limit=4)
    assert result == hits
