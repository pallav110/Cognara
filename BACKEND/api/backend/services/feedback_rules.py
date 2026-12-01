"""
Feedback Rules Service

Handles rule distillation, vector storage (Qdrant), embeddings (Google GenAI),
and semantic retrieval for the AI self-correction system.
"""
import uuid
import os
import asyncio
import logging
from datetime import datetime, timezone
from typing import List, Optional, Dict, Any
from collections import defaultdict

from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance, VectorParams, PointStruct,
    Filter, FieldCondition, MatchValue, PointIdsList,
)
from google import genai
from sqlalchemy import select
from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession

from services.llm_provider import get_llm_lite
from models import Feedback
from services.runtime_settings import get_gemini_api_key


logger = logging.getLogger(__name__)

# =============================================================================
# Constants
# =============================================================================
COLLECTION_NAME = "feedback_rules"
EMBEDDING_MODEL = "gemini-embedding-001"
EMBEDDING_DIMENSIONS = 768  # Reduced from 3072 via MRL — 4x smaller, minimal accuracy loss
QDRANT_STORAGE_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "qdrant_data")

# =============================================================================
# Singleton Clients
# =============================================================================
from services.vector_db import get_qdrant_client


_genai_client: Optional[genai.Client] = None
_scope_rebuild_locks: Dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

def get_genai_client() -> genai.Client:
    """Get or create a singleton Google GenAI client for embeddings."""
    global _genai_client
    api_key = get_gemini_api_key()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not configured in superadmin runtime settings.")
    current_key = getattr(_genai_client, "_spx_api_key", None) if _genai_client is not None else None
    if _genai_client is None or current_key != api_key:
        _genai_client = genai.Client(api_key=api_key)
        setattr(_genai_client, "_spx_api_key", api_key)
        logger.info("Google GenAI client initialized")
    return _genai_client


# =============================================================================
# Collection Management
# =============================================================================
async def init_qdrant_collection():
    """
    Ensure the feedback_rules collection exists in Qdrant with the correct dimensions.
    If the collection exists but has wrong dimensions (e.g. migrating 3072 -> 768),
    it will be deleted and recreated automatically.
    Called during app startup in main.py lifespan.
    """
    client = get_qdrant_client()
    collections = client.get_collections().collections
    collection_names = [c.name for c in collections]

    if COLLECTION_NAME in collection_names:
        # Check if dimensions match — recreate if not (handles MRL size migration)
        info = client.get_collection(COLLECTION_NAME)
        existing_dim = info.config.params.vectors.size
        if existing_dim != EMBEDDING_DIMENSIONS:
            logger.warning(
                f"Qdrant collection '{COLLECTION_NAME}' has dim={existing_dim}, "
                f"expected {EMBEDDING_DIMENSIONS}. Recreating (existing rules will be cleared)."
            )
            client.delete_collection(COLLECTION_NAME)
            collection_names = []  # fall through to create

    if COLLECTION_NAME not in collection_names:
        client.create_collection(
            collection_name=COLLECTION_NAME,
            vectors_config=VectorParams(
                size=EMBEDDING_DIMENSIONS,
                distance=Distance.COSINE
            )
        )
        logger.info(f"Created Qdrant collection '{COLLECTION_NAME}' ({EMBEDDING_DIMENSIONS}-dim, Cosine)")
    else:
        logger.info(f"Qdrant collection '{COLLECTION_NAME}' already exists ({EMBEDDING_DIMENSIONS}-dim)")


# =============================================================================
# Embedding
# =============================================================================
def embed_text(text: str, task_type: str = "RETRIEVAL_QUERY") -> List[float]:
    """
    Generate a vector embedding for the given text using Google's
    gemini-embedding-001 model via the google-genai SDK.

    task_type: RETRIEVAL_QUERY for search queries, RETRIEVAL_DOCUMENT for stored rules.
    output_dimensionality: 768 (reduced from 3072 via Matryoshka — 4x smaller, minimal loss).
    """
    client = get_genai_client()
    result = client.models.embed_content(
        model=EMBEDDING_MODEL,
        contents=text,
        config={
            "task_type": task_type,
            "output_dimensionality": EMBEDDING_DIMENSIONS,
        }
    )
    return result.embeddings[0].values


# =============================================================================
# Rule Distillation
# =============================================================================
async def distill_rule(original_query: str, original_sql: str, user_comment: str) -> str:
    """
    Use Gemini Flash Lite to distill a user's raw feedback comment into
    a structured, actionable rule.

    Returns a rule string in the format:
    "WHEN [situation], DO [correct action] / DO NOT [incorrect action]. REASON: [why]"
    """
    distillation_prompt = f"""You are a rules engine. Your job is to distill user feedback into a single, concise, actionable rule for an AI SQL agent.

Context:
- User asked: "{original_query}"
- AI generated SQL: "{original_sql}"
- User's correction/complaint: "{user_comment}"

Generate exactly ONE rule in this format:
WHEN [situation], DO [correct action] / DO NOT [incorrect action]. REASON: [why]

Rules:
- Be specific about table names, column names, or logic errors mentioned.
- Keep the rule under 200 characters.
- Do NOT include any explanation, preamble, or extra text. Output ONLY the rule.

Rule:"""

    try:
        response = await get_llm_lite().ainvoke(distillation_prompt)
        rule_text = response.content.strip()
        # Clean up any markdown artifacts
        rule_text = rule_text.replace("```", "").strip()
        return rule_text
    except Exception as e:
        logger.error(f"Rule distillation failed: {e}")
        # Fallback: use a simplified version of the user comment
        return f"WHEN querying about '{original_query}', note user feedback: {user_comment}"


# =============================================================================
# Store Rule (Write Path)
# =============================================================================
async def store_rule(
    company_id: str,
    connection_id: int,
    user_id: int,
    feedback_type: str,
    user_comment: Optional[str],
    original_query: Optional[str],
    original_sql: Optional[str],
    proposed_sql: Optional[List[str]],
    rule_text: Optional[str],
    session_id: Optional[int] = None,
    message_id: Optional[int] = None,
    is_active: bool = True,
) -> str:
    """
    Embed the rule text and upsert it into Qdrant as a new point.
    Returns the generated UUID for the point.

    Note: MySQL backup is handled separately in the router.
    """
    point_id = str(uuid.uuid4())

    # Only embed if we have rule text (not_satisfied with a distilled rule)
    text_to_embed = rule_text or user_comment or original_query or "feedback"
    # Use RETRIEVAL_DOCUMENT so stored vectors are optimised for asymmetric retrieval
    vector = embed_text(text_to_embed, task_type="RETRIEVAL_DOCUMENT")

    payload = {
        "company_id": company_id,
        "connection_id": connection_id,
        "user_id": user_id,
        "feedback_type": feedback_type,
        "user_comment": user_comment,
        "original_query": original_query,
        "original_sql": original_sql,
        "proposed_sql": proposed_sql,
        "rule_text": rule_text,
        "is_active": bool(is_active),
        "session_id": session_id,
        "message_id": message_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

    client = get_qdrant_client()
    await asyncio.to_thread(
        client.upsert,
        collection_name=COLLECTION_NAME,
        points=[
            PointStruct(
                id=point_id,
                vector=vector,
                payload=payload
            )
        ]
    )

    logger.info(f"Stored feedback rule {point_id} in Qdrant (company={company_id}, conn={connection_id})")
    return point_id


# =============================================================================
# Rebuild (DB -> Qdrant)
# =============================================================================
def _scope_filter(company_id: str, connection_id: int) -> Filter:
    return Filter(
        must=[
            FieldCondition(key="company_id", match=MatchValue(value=company_id)),
            FieldCondition(key="connection_id", match=MatchValue(value=connection_id)),
        ]
    )


def _scope_has_points_sync(company_id: str, connection_id: int) -> bool:
    client = get_qdrant_client()
    count_result = client.count(
        collection_name=COLLECTION_NAME,
        count_filter=_scope_filter(company_id, connection_id),
        exact=True,
    )
    return (count_result.count or 0) > 0


def _build_points_from_rows_sync(rows: List[Dict[str, Any]]) -> List[PointStruct]:
    rebuilt_points: List[PointStruct] = []
    for row in rows:
        text_to_embed = row["rule_text"] or row["user_comment"] or row["original_query"] or "feedback"
        vector = embed_text(text_to_embed, task_type="RETRIEVAL_DOCUMENT")
        payload = {
            "company_id": row["company_id"],
            "connection_id": row["connection_id"],
            "user_id": row["user_id"],
            "feedback_type": row["feedback_type"],
            "user_comment": row["user_comment"],
            "original_query": row["original_query"],
            "original_sql": row["original_sql"],
            "rule_text": row["rule_text"],
            "is_active": row["is_active"],
            "session_id": row["session_id"],
            "message_id": row["message_id"],
            "created_at": row["created_at"],
        }
        rebuilt_points.append(
            PointStruct(
                id=row["qdrant_point_id"],
                vector=vector,
                payload=payload,
            )
        )
    return rebuilt_points


async def ensure_qdrant_rules_for_scope(
    company_id: str,
    connection_id: int,
    db: Optional[AsyncSession],
) -> int:
    """
    Lazy self-heal for feedback vectors.
    If a company+connection scope is missing in Qdrant, repopulate it from SQL feedback rows.
    Only ACTIVE rules (is_active=1) are upserted — inactive rules must not appear in Qdrant.
    Returns number of points upserted.
    """
    global _qdrant_client

    if db is None:
        return 0

    lock_key = f"{company_id}:{connection_id}"
    async with _scope_rebuild_locks[lock_key]:
        try:
            if await asyncio.to_thread(_scope_has_points_sync, company_id, connection_id):
                return 0
        except Exception as e:
            logger.warning(
                "Feedback scope existence check failed for company=%s conn=%s: %s",
                company_id,
                connection_id,
                e,
            )
            try:
                # Reset the singleton so a fresh client is created after re-init
                _qdrant_client = None
                await init_qdrant_collection()
            except Exception as init_error:
                logger.warning(
                    "Failed to initialize Qdrant collection before rebuild (company=%s conn=%s): %s",
                    company_id,
                    connection_id,
                    init_error,
                )
                return 0

        # ── Only fetch ACTIVE rules ──────────────────────────────────────────
        # Inactive rules must NOT be stored in Qdrant so that the is_active
        # filter in _search_rules_sync works even after a full Qdrant rebuild.
        result = await db.execute(
            select(Feedback).where(
                Feedback.company_id == company_id,
                Feedback.connection_id == connection_id,
                Feedback.is_active == 1,
            )
        )
        rows = result.scalars().all()
        if not rows:
            return 0

        row_data = [
            {
                "qdrant_point_id": row.qdrant_point_id,
                "company_id": row.company_id,
                "connection_id": row.connection_id,
                "user_id": row.user_id,
                "feedback_type": row.feedback_type,
                "user_comment": row.user_comment,
                "original_query": row.original_query,
                "original_sql": row.original_sql,
                "rule_text": row.rule_text,
                "is_active": True,  # Only active rows are rebuilt
                "session_id": row.session_id,
                "message_id": row.message_id,
                "created_at": row.created_at.isoformat() if row.created_at else "",
            }
            for row in rows
        ]
        rebuilt_points = await asyncio.to_thread(_build_points_from_rows_sync, row_data)
        if not rebuilt_points:
            return 0

        await asyncio.to_thread(
            get_qdrant_client().upsert,
            COLLECTION_NAME,
            rebuilt_points,
        )
        logger.info(
            "Rebuilt %s active feedback vectors from DB for company=%s conn=%s",
            len(rebuilt_points),
            company_id,
            connection_id,
        )
        return len(rebuilt_points)


async def prewarm_feedback_rules_for_connections(
    company_id: str,
    connection_ids: List[int],
    db: Optional[AsyncSession],
) -> Dict[int, int]:
    """
    Ensure feedback vectors exist in Qdrant for the given connections.
    Returns map of connection_id -> number of points rebuilt.
    """
    results: Dict[int, int] = {}
    if db is None or not company_id:
        return results

    async def _prewarm_one(cid: int) -> tuple[int, int]:
        rebuilt = await ensure_qdrant_rules_for_scope(
            company_id=company_id,
            connection_id=cid,
            db=db,
        )
        return cid, rebuilt

    tasks = [_prewarm_one(cid) for cid in connection_ids]
    for cid, rebuilt in await asyncio.gather(*tasks, return_exceptions=False):
        results[cid] = rebuilt
    return results


# =============================================================================
# Retrieve Rules (Read Path)
# =============================================================================
def _search_rules_sync(
    query: str,
    company_id: str,
    connection_id: int,
    top_k: int = 5
) -> List[str]:
    """
    Synchronous helper that performs the embedding + Qdrant search.
    Called via asyncio.to_thread() to avoid blocking the event loop.
    """
    client = get_qdrant_client()

    # Check if collection has any points first
    collection_info = client.get_collection(COLLECTION_NAME)
    if collection_info.points_count == 0:
        return []

    query_vector = embed_text(query)

    search_filter = Filter(
        must=[
            FieldCondition(key="company_id", match=MatchValue(value=company_id)),
            FieldCondition(key="connection_id", match=MatchValue(value=connection_id)),
            FieldCondition(key="is_active", match=MatchValue(value=True)),
            FieldCondition(key="feedback_type", match=MatchValue(value="not_satisfied")),
        ]
    )

    query_response = client.query_points(
        collection_name=COLLECTION_NAME,
        query=query_vector,
        query_filter=search_filter,
        limit=top_k * 2,
    )

    rules = []
    for hit in query_response.points:
        if hit.score < 0.60:
            continue
        rule_text = hit.payload.get("rule_text")
        ts = hit.payload.get("created_at", "")
        if rule_text:
            # Fully distilled rule from a user with feedback permission
            rules.append((ts, rule_text, hit.score))
        else:
            # Signal-only feedback (user without comment permission clicked 👎)
            # Synthesise a hint so the AI knows to try a different approach
            orig_q = hit.payload.get("original_query", "")
            orig_sql = hit.payload.get("original_sql", "")
            fb_type = hit.payload.get("feedback_type", "")
            if orig_q and fb_type == "not_satisfied":
                rules.append((ts,
                    f"WHEN querying about '{orig_q}', a previous SQL attempt "
                    f"was marked unsatisfactory: {orig_sql}. Try a different approach.",
                    hit.score
                ))

    # Sort newest → oldest so rule #1 is always the most recent and highest-priority
    rules.sort(key=lambda x: x[0], reverse=True)
    rules = rules[:top_k]
    logger.info(f"Retrieved {len(rules)} feedback rules for query (company={company_id}, conn={connection_id})")
    return [{"text": r, "score": s} for _, r, s in rules]


async def get_relevant_rules(
    query: str,
    company_id: str,
    connection_id: int,
    top_k: int = 5,
    db: Optional[AsyncSession] = None,
) -> List[str]:
    """
    Semantic search for relevant rules scoped to the given company + connection.
    Returns a list of rule_text strings (only active, not_satisfied rules).
    Runs blocking I/O (embedding API + Qdrant search) in a thread pool.
    """
    # Fast DB gate:
    # If there are no active "not_satisfied" rows for this scope,
    # skip all vector/embedding work entirely.
    if db is not None and company_id and connection_id:
        pending_count_result = await db.execute(
            select(func.count())
            .select_from(Feedback)
            .where(
                Feedback.company_id == company_id,
                Feedback.connection_id == connection_id,
                Feedback.is_active == 1,
                Feedback.feedback_type == "not_satisfied",
            )
        )
        pending_count = int(pending_count_result.scalar() or 0)
        if pending_count == 0:
            return []

    await ensure_qdrant_rules_for_scope(
        company_id=company_id,
        connection_id=connection_id,
        db=db,
    )
    return await asyncio.to_thread(
        _search_rules_sync, query, company_id, connection_id, top_k
    )


# =============================================================================
# List Rules (Admin / Scroll API)
# =============================================================================
async def list_rules(
    company_id: str,
    connection_id: int,
    limit: int = 20,
    offset: Optional[str] = None,
    db: Optional[AsyncSession] = None,
) -> Dict[str, Any]:
    """
    Paginated list of all feedback for a company + connection using Qdrant scroll API.
    Returns dict with 'rules' list and 'next_offset' for pagination.
    """
    await ensure_qdrant_rules_for_scope(
        company_id=company_id,
        connection_id=connection_id,
        db=db,
    )
    client = get_qdrant_client()

    scroll_filter = Filter(
        must=[
            FieldCondition(key="company_id", match=MatchValue(value=company_id)),
            FieldCondition(key="connection_id", match=MatchValue(value=connection_id)),
        ]
    )

    results, next_offset = client.scroll(
        collection_name=COLLECTION_NAME,
        scroll_filter=scroll_filter,
        limit=limit,
        offset=offset,
        with_payload=True,
        with_vectors=False,
    )

    rules = []
    for point in results:
        payload = point.payload
        rules.append({
            "id": point.id,
            "feedback_type": payload.get("feedback_type"),
            "user_comment": payload.get("user_comment"),
            "original_query": payload.get("original_query"),
            "original_sql": payload.get("original_sql"),
            "proposed_sql": payload.get("proposed_sql"),
            "rule_text": payload.get("rule_text"),
            "is_active": payload.get("is_active", True),
            "created_at": payload.get("created_at", ""),
        })

    return {
        "rules": rules,
        "next_offset": str(next_offset) if next_offset else None,
    }


# =============================================================================
# Update Rule (Admin PATCH)
# =============================================================================
async def update_rule(
    point_id: str,
    is_active: Optional[bool] = None,
    rule_text: Optional[str] = None,
    proposed_sql: Optional[str] = None,
) -> bool:
    """
    Update a point's payload in Qdrant (toggle is_active, edit rule_text, or set proposed_sql).
    When is_active=False, the point is DELETED from Qdrant so it can NEVER
    be matched by the search filter — this is the safest approach.
    When is_active=True (re-activation), the point payload is restored.
    Returns True if the point exists and was updated.
    """
    client = get_qdrant_client()

    # Build payload update
    payload_update = {}
    if is_active is not None:
        payload_update["is_active"] = is_active
    if rule_text is not None:
        payload_update["rule_text"] = rule_text
    if proposed_sql is not None:
        payload_update["proposed_sql"] = proposed_sql

    if not payload_update:
        return False

    # Update payload in place
    await asyncio.to_thread(
        client.set_payload,
        collection_name=COLLECTION_NAME,
        payload=payload_update,
        points=[point_id],
    )

    # If rule_text changed, re-embed and update the vector
    if rule_text is not None:
        new_vector = await asyncio.to_thread(embed_text, rule_text, "RETRIEVAL_DOCUMENT")
        await asyncio.to_thread(
            client.update_vectors,
            collection_name=COLLECTION_NAME,
            points=[
                PointStruct(
                    id=point_id,
                    vector=new_vector,
                    payload={},  # payload already updated above
                )
            ]
        )

    logger.info(f"Updated feedback rule {point_id}: {payload_update}")
    return True
