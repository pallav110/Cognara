"""Background semantic enrichment for ingested documents.

Two tiers, Metabase-style:
1. ``deterministic_profile`` — computed inside the ingest job from the chunk
   pack (headings, pages, sheets, a text sample). No model call, so the
   document is chat-ready the moment indexing finishes.
2. ``run_doc_enrichment`` — async Celery task (``document_summary`` queue)
   that turns the stored sample into a summary, topics, entities and glossary
   for the Proactive Engine router and composer. Failure never affects Q&A.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from pydantic import BaseModel, Field

from document_intelligence.models import ChunkPack
from document_intelligence.observability import log_event

logger = logging.getLogger(__name__)

ENRICH_QUEUED = "queued"
ENRICH_COMPLETED = "completed"
ENRICH_FAILED = "failed"
ENRICH_SKIPPED = "skipped"

_SAMPLE_CHUNK_CHARS = 1200


def deterministic_profile(pack: ChunkPack, *, pages_count: Optional[int], max_chunks: int) -> dict[str, Any]:
    headings: list[str] = []
    seen: set[str] = set()
    sheets: list[str] = []
    for chunk in pack.chunks:
        heading = (chunk.heading_text or "").strip()
        if heading and heading.lower() not in seen and len(heading) <= 160:
            seen.add(heading.lower())
            headings.append(heading)
        citation = chunk.citation or ""
        if "sheet:" in citation:
            name = citation.split("sheet:", 1)[1].split()[0].strip()
            if name and name not in sheets:
                sheets.append(name)
    sample = [
        {"heading": c.heading_text, "page": c.page_start, "text": (c.text or "")[:_SAMPLE_CHUNK_CHARS]}
        for c in pack.chunks[: max(1, max_chunks)]
        if (c.text or "").strip()
    ]
    return {
        "tier": "deterministic",
        "filename": pack.filename,
        "pages": pages_count,
        "chunk_count": pack.chunk_count,
        "headings": headings[:40],
        "sheets": sheets[:20],
        "sample": sample,
    }


class _Enriched(BaseModel):
    summary: str = Field(description="2-3 sentence summary of what the document is and covers")
    doc_type: str = Field(description="e.g. policy, contract, invoice, report, manual, spreadsheet, research paper")
    topics: list[str] = Field(default_factory=list, description="Up to 10 key topics")
    entities: list[str] = Field(default_factory=list, description="Up to 15 named entities, products, metrics or KPIs")
    glossary: dict[str, str] = Field(default_factory=dict, description="Up to 10 domain terms defined in the document")
    answerable_questions: list[str] = Field(default_factory=list, description="Up to 5 questions this document answers")


async def run_doc_enrichment(job_id: str) -> dict[str, Any]:
    from sqlalchemy import select

    from config.database import db_manager
    from models import DocIntelIngestJob
    from proactive_engine.llm_pool import get_engine_lite_llm

    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()
    async with db_manager.SessionLocal() as db:
        job = (await db.execute(select(DocIntelIngestJob).where(DocIntelIngestJob.id == job_id))).scalar_one_or_none()
        if job is None:
            return {"status": "missing", "job_id": job_id}
        profile = dict(job.semantic_profile_json or {})
        sample = profile.get("sample") or []
        if not sample:
            job.enrich_status = ENRICH_SKIPPED
            await db.commit()
            return {"status": ENRICH_SKIPPED, "job_id": job_id}

        excerpt = "\n\n".join(
            f"[{s.get('heading') or 'section'} p{s.get('page') or '?'}] {s.get('text') or ''}" for s in sample
        )
        prompt = (
            "Profile this document for a business assistant that routes questions between documents "
            "and databases. Use only the text given; do not guess beyond it.\n\n"
            f"FILENAME: {job.filename}\nHEADINGS: {', '.join(profile.get('headings') or [])[:1500]}\n\n"
            f"EXCERPTS:\n{excerpt[:14000]}"
        )
        try:
            enriched: _Enriched = await get_engine_lite_llm().with_structured_output(_Enriched).ainvoke(prompt)
        except Exception as exc:  # noqa: BLE001
            job.enrich_status = ENRICH_FAILED
            await db.commit()
            log_event(logger, "enrich_failed", job_id=job_id, err=f"{type(exc).__name__}: {exc}"[:300])
            return {"status": ENRICH_FAILED, "job_id": job_id}

        profile.pop("sample", None)
        profile.update(
            {
                "tier": "semantic",
                "summary": enriched.summary,
                "doc_type": enriched.doc_type,
                "topics": enriched.topics[:10],
                "entities": enriched.entities[:15],
                "glossary": dict(list(enriched.glossary.items())[:10]),
                "answerable_questions": enriched.answerable_questions[:5],
            }
        )
        job.semantic_profile_json = profile
        job.enrich_status = ENRICH_COMPLETED
        await db.commit()
        log_event(
            logger,
            "enrich_completed",
            job_id=job_id,
            topics=len(profile["topics"]),
            entities=len(profile["entities"]),
        )
        return {"status": ENRICH_COMPLETED, "job_id": job_id}
