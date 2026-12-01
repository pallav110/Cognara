"""Tests for the Map phase — prompt selection by source_type, stubbed LLM."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from onboard_company.pipeline.mapper import MapOutput, map_chunk, map_chunks
from onboard_company.pipeline.prompts import DOCUMENT_MAP_PROMPT, WEBSITE_MAP_PROMPT


def _make_llm_mock(output: MapOutput):
    structured_mock = MagicMock()
    structured_mock.ainvoke = AsyncMock(return_value=output)
    llm_mock = MagicMock()
    llm_mock.with_structured_output.return_value = structured_mock
    return llm_mock, structured_mock


@pytest.mark.asyncio
async def test_map_chunk_uses_website_prompt_for_website_source_type():
    output = MapOutput(facts=["Acme sells widgets."], glossary=[])
    llm_mock, structured_mock = _make_llm_mock(output)
    chunk = {"source": "https://acme.com/about", "source_type": "website", "text": "Acme is a widget company."}

    with patch("onboard_company.pipeline.mapper.get_llm_lite", return_value=llm_mock):
        result = await map_chunk(chunk)

    prompt_used = structured_mock.ainvoke.call_args[0][0]
    assert prompt_used == WEBSITE_MAP_PROMPT.format(source=chunk["source"], text=chunk["text"])
    assert result == {"facts": ["Acme sells widgets."], "glossary": []}


@pytest.mark.asyncio
async def test_map_chunk_uses_document_prompt_for_document_source_type():
    output = MapOutput(facts=[], glossary=[])
    llm_mock, structured_mock = _make_llm_mock(output)
    chunk = {"source": "handbook.pdf", "source_type": "document", "text": "Only managers approve refunds."}

    with patch("onboard_company.pipeline.mapper.get_llm_lite", return_value=llm_mock):
        await map_chunk(chunk)

    prompt_used = structured_mock.ainvoke.call_args[0][0]
    assert prompt_used == DOCUMENT_MAP_PROMPT.format(source=chunk["source"], text=chunk["text"])


@pytest.mark.asyncio
async def test_map_chunk_output_schema_includes_glossary_hint_fields():
    output = MapOutput(
        facts=["fact one"],
        glossary=[{
            "term": "MRR",
            "definition": "Monthly recurring revenue.",
            "mentioned_table_hint": "subscriptions",
            "mentioned_column_hints": ["subscriptions.amount"],
            "aliases": ["Recurring Revenue"],
        }],
    )
    llm_mock, _ = _make_llm_mock(output)
    chunk = {"source": "handbook.pdf", "source_type": "document", "text": "MRR is monthly recurring revenue."}

    with patch("onboard_company.pipeline.mapper.get_llm_lite", return_value=llm_mock):
        result = await map_chunk(chunk)

    assert result["facts"] == ["fact one"]
    assert result["glossary"] == [{
        "term": "MRR",
        "definition": "Monthly recurring revenue.",
        "mentioned_table_hint": "subscriptions",
        "mentioned_column_hints": ["subscriptions.amount"],
        "aliases": ["Recurring Revenue"],
    }]


@pytest.mark.asyncio
async def test_map_chunk_returns_empty_lists_on_llm_failure():
    llm_mock = MagicMock()
    structured_mock = MagicMock()
    structured_mock.ainvoke = AsyncMock(side_effect=RuntimeError("boom"))
    llm_mock.with_structured_output.return_value = structured_mock
    chunk = {"source": "handbook.pdf", "source_type": "document", "text": "text"}

    with patch("onboard_company.pipeline.mapper.get_llm_lite", return_value=llm_mock):
        result = await map_chunk(chunk)

    assert result == {"facts": [], "glossary": []}


@pytest.mark.asyncio
async def test_map_chunk_defaults_to_document_prompt_for_unknown_source_type():
    output = MapOutput(facts=[], glossary=[])
    llm_mock, structured_mock = _make_llm_mock(output)
    chunk = {"source": "s", "source_type": "unknown", "text": "t"}

    with patch("onboard_company.pipeline.mapper.get_llm_lite", return_value=llm_mock):
        await map_chunk(chunk)

    prompt_used = structured_mock.ainvoke.call_args[0][0]
    assert prompt_used == DOCUMENT_MAP_PROMPT.format(source=chunk["source"], text=chunk["text"])


@pytest.mark.asyncio
async def test_map_chunks_runs_all_chunks_concurrently():
    output = MapOutput(facts=["fact"], glossary=[])
    llm_mock, structured_mock = _make_llm_mock(output)
    chunks = [
        {"source": "a", "source_type": "website", "text": "a text"},
        {"source": "b", "source_type": "document", "text": "b text"},
    ]

    with patch("onboard_company.pipeline.mapper.get_llm_lite", return_value=llm_mock):
        results = await map_chunks(chunks)

    assert len(results) == 2
    assert all(r == {"facts": ["fact"], "glossary": []} for r in results)
    assert structured_mock.ainvoke.call_count == 2
