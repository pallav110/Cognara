"""Tests for run_ingestion orchestration (Split → Map → Reduce → Embed → Upsert).

Map/Reduce LLM calls and the Qdrant upsert are stubbed; this verifies the wiring
produces the 3 record shapes (profile/fact/glossary) exit criterion for Phase 3.
"""
from unittest.mock import AsyncMock, patch

import pytest

from onboard_company.constants import DocType
from onboard_company.pipeline import ingest

ITEMS = [
    {"source": "https://acme.com/about", "source_type": "website", "text": "Acme sells widgets to retailers."},
    {"source": "handbook.pdf", "source_type": "document", "text": "MRR is monthly recurring revenue."},
]

MAP_RESULTS = [
    {"facts": ["Acme sells widgets to retailers."], "glossary": []},
    {
        "facts": ["Refunds require manager approval."],
        "glossary": [{
            "term": "MRR",
            "definition": "Monthly recurring revenue.",
            "mentioned_table_hint": "",
            "mentioned_column_hints": [],
            "aliases": [],
        }],
    },
]


@pytest.mark.asyncio
async def test_run_ingestion_builds_all_three_record_types_and_upserts():
    with patch.object(ingest, "chunk_texts", return_value=[
            {"source": ITEMS[0]["source"], "source_type": "website", "text": ITEMS[0]["text"]},
            {"source": ITEMS[1]["source"], "source_type": "document", "text": ITEMS[1]["text"]},
         ]), \
         patch.object(ingest, "map_chunks", new=AsyncMock(return_value=MAP_RESULTS)), \
         patch.object(ingest, "get_all_facts", return_value=["Existing fact."]), \
         patch.object(ingest, "reduce_profile", new=AsyncMock(return_value="Acme sells widgets to retailers.")), \
         patch.object(ingest, "upsert_records") as mock_upsert:
        result = await ingest.run_ingestion("job-1", "acme_co", ITEMS)

    assert result["company_profile"] == "Acme sells widgets to retailers."
    assert result["fact_count"] == 2
    assert result["glossary"][0]["term"] == "MRR"

    mock_upsert.assert_called_once()
    company_code, records = mock_upsert.call_args[0]
    assert company_code == "acme_co"

    doc_types = {r["doc_type"] for r in records}
    assert doc_types == {DocType.COMPANY_PROFILE.value, DocType.COMPANY_FACT.value, DocType.GLOSSARY_TERM.value}

    glossary_record = next(r for r in records if r["doc_type"] == DocType.GLOSSARY_TERM.value)
    assert glossary_record["schema_linked"] is False
    assert glossary_record["related_table"] is None

    fact_records = [r for r in records if r["doc_type"] == DocType.COMPANY_FACT.value]
    assert all("source" in r for r in fact_records)


@pytest.mark.asyncio
async def test_run_ingestion_calls_progress_cb_at_each_stage():
    progress_cb = AsyncMock()
    with patch.object(ingest, "chunk_texts", return_value=[]), \
         patch.object(ingest, "map_chunks", new=AsyncMock(return_value=[])), \
         patch.object(ingest, "get_all_facts", return_value=[]), \
         patch.object(ingest, "reduce_profile", new=AsyncMock(return_value="")), \
         patch.object(ingest, "upsert_records"):
        await ingest.run_ingestion("job-2", "acme_co", [], progress_cb=progress_cb)

    steps = [call.args[2] for call in progress_cb.call_args_list]
    assert steps == ["chunking", "mapping", "reducing", "embedding_and_upserting", "complete"]
    assert progress_cb.call_args_list[-1].args[0] == "complete"
