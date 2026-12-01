"""Qdrant storage layer for per-company onboarding info (company_info_{company_code}).

Mirrors the per-company collection pattern in services/vector_db.py
(`_context_kb_collection_name` / `init_context_kb_collection` / `upsert_context_rule` /
`search_context_rules`) so onboarding data lives in its own collection but follows the
same client, embedding, and named-vector conventions.
"""
import datetime as _dt
import logging
import re
import uuid as _uuid
from typing import Any, Dict, List, Optional

from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    MatchValue,
    PointStruct,
    VectorParams,
)

from onboard_company.constants import DocType
from services.vector_db import VECTOR_SIZE, get_gemini_embeddings, get_qdrant_client

logger = logging.getLogger(__name__)


def collection_name(company_code: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9_-]", "_", company_code)
    return f"company_info_{safe}"


def init_company_info_collection(company_code: str) -> None:
    """Ensure the per-company company_info collection exists in Qdrant."""
    collection = collection_name(company_code)
    client = get_qdrant_client()
    if not client.collection_exists(collection):
        client.create_collection(
            collection_name=collection,
            vectors_config={"dense": VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE)},
        )
        logger.info("Created company_info collection: %s", collection)


def _normalize_term(term: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", term.strip().lower()).strip("_")


def _point_id_for(company_code: str, doc_type: str, record: Dict[str, Any]) -> str:
    """Point ID scheme per the append-hybrid re-ingestion rule (plan §0.4)."""
    if doc_type == DocType.COMPANY_PROFILE.value:
        return str(_uuid.uuid5(_uuid.NAMESPACE_URL, f"profile::{company_code}"))
    if doc_type == DocType.GLOSSARY_TERM.value:
        normalized = _normalize_term(record.get("term", ""))
        return str(_uuid.uuid5(_uuid.NAMESPACE_URL, f"term::{company_code}::{normalized}"))
    # company_fact: fresh UUID each run so facts accumulate.
    return str(_uuid.uuid4())


def _embedding_text(doc_type: str, record: Dict[str, Any]) -> str:
    if doc_type == DocType.GLOSSARY_TERM.value:
        term = record.get("term", "")
        definition = record.get("definition", "")
        aliases = record.get("aliases") or []
        alias_text = f" Aliases: {', '.join(aliases)}." if aliases else ""
        return f"{term}: {definition}{alias_text}"
    return record.get("text", "")


def upsert_records(company_code: str, records: List[Dict[str, Any]]) -> None:
    """Embed and upsert a batch of onboarding records into the company's collection.

    Each record must carry `doc_type` (one of DocType values) plus the shape-specific
    fields from design doc §4.2 (A: company_profile, B: company_fact, C: glossary_term).
    Point IDs follow the append-hybrid scheme: facts append, profile replaces, glossary
    merges by normalized term.
    """
    if not records:
        return

    init_company_info_collection(company_code)
    collection = collection_name(company_code)

    texts = [_embedding_text(r["doc_type"], r) for r in records]
    vectors = get_gemini_embeddings(texts, task_type="RETRIEVAL_DOCUMENT")

    now = _dt.datetime.now(_dt.timezone.utc).isoformat() + "Z"
    points = []
    for record, vector in zip(records, vectors):
        doc_type = record["doc_type"]
        payload = {**record, "company_code": company_code, "created_at": record.get("created_at", now)}
        point_id = _point_id_for(company_code, doc_type, record)
        points.append(PointStruct(id=point_id, vector={"dense": vector}, payload=payload))

    get_qdrant_client().upsert(collection_name=collection, points=points)
    logger.info("Upserted %d company_info records (company=%s)", len(points), company_code)


def search_by_doc_type(
    company_code: str,
    query: str,
    doc_type: str,
    limit: int = 5,
) -> List[Dict[str, Any]]:
    """Semantic search scoped to one doc_type within the company's collection."""
    collection = collection_name(company_code)
    client = get_qdrant_client()
    if not client.collection_exists(collection):
        return []

    query_vector = get_gemini_embeddings([query], task_type="RETRIEVAL_QUERY")[0]

    query_response = client.query_points(
        collection_name=collection,
        query=query_vector,
        using="dense",
        query_filter=Filter(must=[FieldCondition(key="doc_type", match=MatchValue(value=doc_type))]),
        limit=limit,
    )
    return [hit.payload or {} for hit in query_response.points]


def get_single_by_doc_type(company_code: str, doc_type: str) -> Optional[Dict[str, Any]]:
    """Fetch one record of a given doc_type via scroll (no embedding needed).

    Used for the company_profile record, which is unique per company and doesn't need
    semantic search to locate.
    """
    collection = collection_name(company_code)
    client = get_qdrant_client()
    if not client.collection_exists(collection):
        return None

    records, _ = client.scroll(
        collection_name=collection,
        scroll_filter=Filter(must=[FieldCondition(key="doc_type", match=MatchValue(value=doc_type))]),
        limit=1,
        with_payload=True,
        with_vectors=False,
    )
    return records[0].payload if records else None


def get_all_facts(company_code: str) -> List[str]:
    """Fetch all stored company_fact records' texts from the collection."""
    collection = collection_name(company_code)
    client = get_qdrant_client()
    if not client.collection_exists(collection):
        return []

    facts = []
    next_offset = None
    while True:
        records, next_offset = client.scroll(
            collection_name=collection,
            scroll_filter=Filter(
                must=[FieldCondition(key="doc_type", match=MatchValue(value=DocType.COMPANY_FACT.value))]
            ),
            limit=256,
            offset=next_offset,
            with_payload=True,
            with_vectors=False,
        )
        for record in records:
            text = (record.payload or {}).get("text")
            if text:
                facts.append(text)
        if next_offset is None:
            break
    return facts




def list_sources(company_code: str) -> List[Dict[str, Any]]:
    """Distinct ingested sources with per-source record counts, for the admin UI."""
    collection = collection_name(company_code)
    client = get_qdrant_client()
    if not client.collection_exists(collection):
        return []

    counts: Dict[str, int] = {}
    next_offset = None
    while True:
        records, next_offset = client.scroll(
            collection_name=collection,
            limit=256,
            offset=next_offset,
            with_payload=True,
            with_vectors=False,
        )
        for record in records:
            source = (record.payload or {}).get("source")
            if source:
                counts[source] = counts.get(source, 0) + 1
        if next_offset is None:
            break

    return [{"source": source, "doc_count": count} for source, count in counts.items()]


def delete_by_source(company_code: str, source: str) -> None:
    """Delete all records tagged with the given source payload value.

    Removes company_fact/glossary_term records carrying this source cleanly. The merged
    company_profile record is not source-tagged and is left stale until the next
    ingestion regenerates it (see plan §0.4/Phase 1 exit note).
    """
    if not source:
        return
    collection = collection_name(company_code)
    client = get_qdrant_client()
    if not client.collection_exists(collection):
        return
    client.delete(
        collection_name=collection,
        points_selector=Filter(must=[FieldCondition(key="source", match=MatchValue(value=source))]),
    )
    logger.info("Deleted company_info records for source '%s' (company=%s)", source, company_code)


def delete_company_info(company_code: str) -> None:
    """Full purge of a company's company_info collection. Admin 'reset' only."""
    collection = collection_name(company_code)
    client = get_qdrant_client()
    if client.collection_exists(collection):
        client.delete_collection(collection_name=collection)
        logger.info("Deleted company_info collection: %s", collection)
