"""Ingestion orchestration — Split → Map → Reduce → Embed → Upsert (design §5.3).

No pre-delete: re-runs rely entirely on the append-hybrid point-ID scheme in
storage/company_info_store.py (facts append, profile replaces, glossary merges by term).
"""
import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional

from onboard_company.constants import DocType
from onboard_company.pipeline.chunker import chunk_texts
from onboard_company.pipeline.mapper import map_chunks
from onboard_company.pipeline.reducer import reduce_glossary, reduce_profile
from onboard_company.storage.company_info_store import get_all_facts, upsert_records

logger = logging.getLogger(__name__)

ProgressCallback = Optional[Callable[[str, int, str], Awaitable[None]]]


async def _emit(progress_cb: ProgressCallback, step: str, percent: int, status: str = "processing") -> None:
    if progress_cb is not None:
        await progress_cb(status, percent, step)


async def run_ingestion(
    job_id: str,
    company_code: str,
    items: List[Dict[str, Any]],
    progress_cb: ProgressCallback = None,
) -> Dict[str, Any]:
    """Run the full MapReduce ingestion pipeline for a batch of extracted texts.

    `items` is the combined output of extraction (web_extractor.extract_pages() +
    document_extractor.extract_document()), each already tagged by the caller with
    `source_type` ("website" | "document").

    Returns {"company_profile": str, "glossary": list[dict], "fact_count": int} for the
    caller to persist onto the job tracking row (design §5.1).
    """
    await _emit(progress_cb, "chunking", 10)
    chunks = chunk_texts(items)
    logger.info("ingest[%s]: %d chunks from %d sources (company=%s)", job_id, len(chunks), len(items), company_code)

    await _emit(progress_cb, "mapping", 30)
    map_results = await map_chunks(chunks)

    fact_records: List[Dict[str, str]] = []
    glossary_candidates: List[Dict[str, Any]] = []
    for chunk, result in zip(chunks, map_results):
        for fact in result.get("facts") or []:
            fact_records.append({"text": fact, "source": chunk["source"]})
        for candidate in result.get("glossary") or []:
            glossary_candidates.append({**candidate, "source": chunk["source"]})

    await _emit(progress_cb, "reducing", 60)
    try:
        existing_facts = get_all_facts(company_code)
    except Exception as e:
        logger.warning("ingest: failed to retrieve existing facts: %s", e)
        existing_facts = []

    new_facts = [fact["text"] for fact in fact_records]
    all_facts = existing_facts + new_facts

    profile_text = await reduce_profile(all_facts)
    glossary = reduce_glossary(glossary_candidates)

    await _emit(progress_cb, "embedding_and_upserting", 85)
    records: List[Dict[str, Any]] = []
    if profile_text:
        records.append({"doc_type": DocType.COMPANY_PROFILE.value, "text": profile_text})
    for fact in fact_records:
        records.append({"doc_type": DocType.COMPANY_FACT.value, **fact})
    for term in glossary:
        records.append({
            "doc_type": DocType.GLOSSARY_TERM.value,
            "schema_linked": False,
            "related_table": None,
            "related_columns": [],
            **term,
        })

    upsert_records(company_code, records)

    await _emit(progress_cb, "complete", 100, status="complete")
    return {"company_profile": profile_text, "glossary": glossary, "fact_count": len(fact_records)}
