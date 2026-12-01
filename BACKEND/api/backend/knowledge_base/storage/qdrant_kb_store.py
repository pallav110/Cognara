"""
Qdrant KB Store — Embeds and stores KB records in Qdrant vector database.

This module handles:
1. Converting KB records to Qdrant points with embeddings
2. Storing KB records in a dedicated Qdrant collection
3. Retrieving KB records via semantic search
4. Managing KB-specific collection lifecycle

KB records are stored with:
- Dense Vector: Gemini embedding of the record's `embeddingtext` field (semantic search)
- Sparse Vector: BM25 sparse vector from text (keyword search)
- Payload: flat, filterable metadata for efficient retrieval
- Collection: `kb_layer1_knowledge_base` (separate from runtime context)
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import hashlib
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from qdrant_client import QdrantClient, AsyncQdrantClient
from qdrant_client.models import PointStruct, VectorParams, Distance, Filter, FieldCondition, MatchValue, MinShould, SparseVectorParams, SparseVector, PayloadSchemaType, Range

logger = logging.getLogger(__name__)


def classify_embedding_provider_error(exc: BaseException) -> tuple[bool, int]:
    """Classify transient/capacity embedding failures and choose a retry delay."""
    message = str(exc).lower()
    retryable_markers = (
        "resource_exhausted",
        "resource exhausted",
        "prepayment credits",
        "quota exceeded",
        "rate limit",
        "service unavailable",
        "429",
        "503",
    )
    if not any(marker in message for marker in retryable_markers):
        return False, 0
    billing_block = "prepayment" in message or "credits" in message or "billing" in message
    return True, 900 if billing_block else 60


class GeminiEmbeddingFatalError(Exception):
    """Raised when all Gemini embedding retries are exhausted. Pipeline must be marked failed."""


class CollectionSchemaMigrationRequired(Exception):
    """Raised when a Qdrant collection lacks required schema configuration and destructive recreation is disallowed."""
    pass



def _sanitize_collection_segment(value: Any) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", str(value))


def _require_connection_id(connection_id: Any) -> int:
    if connection_id is None or str(connection_id).strip() == "":
        raise ValueError("connection_id is required for connection-scoped Qdrant KB operations")
    try:
        parsed = int(connection_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("connection_id must be an integer") from exc
    if parsed <= 0:
        raise ValueError("connection_id must be a positive integer")
    return parsed


def connection_id_payload_value(connection_id: Any) -> int:
    """Return the canonical integer Qdrant payload value for a connection."""
    return _require_connection_id(connection_id)


def connection_id_filter_value(connection_id: Any) -> int:
    """Backward-compatible alias — prefer connection_id_payload_value for writes."""
    return connection_id_payload_value(connection_id)


def connection_id_match_filter(connection_id: Any) -> Filter:
    """Qdrant filter for connection_id (canonical int + legacy str for numeric IDs)."""
    conn_id = _require_connection_id(connection_id)
    return Filter(
        min_should=MinShould(
            conditions=[
                FieldCondition(key="connection_id", match=MatchValue(value=conn_id)),
                FieldCondition(key="connection_id", match=MatchValue(value=str(conn_id))),
            ],
            min_count=1,
        ),
    )


def _stable_point_id(
    company_code: str,
    connection_id: Any,
    record: Dict[str, Any],
    kb_run_logger: Optional[Any] = None,
) -> str:
    """Generate a deterministic Qdrant point ID from record content.

    Using a content hash (rather than uuid4) means re-running the pipeline
    upserts over existing points instead of creating duplicates.  The key
    includes enough fields to distinguish constraints/metrics/derived-logic
    for the same table while remaining stable across runs.

    Join records use their own key schema (left_table, right_table, left_column,
    right_column, joinsql) because they don't have the table/column/operator/values
    fields used by other record types — without this, all join records would hash
    to the same ID and only one would survive the upsert.
    
    Table records use their own key schema (tablename, sorted-columns) because they store
    the table name in structureddata["tablename"] rather than structureddata["table"].
    Column list is sourced from metadata["columns"] (agent1's output location) with a
    fallback to structureddata["columns"] — this makes the point ID sensitive to column
    additions/deletions so that schema changes produce distinct points rather than
    silently overwriting patched records.
    """
    conn = str(_require_connection_id(connection_id))
    sd = record.get("structureddata") or {}
    record_type = record.get("type", "")
    
    if record_type == "join":
        key = "|".join([
            company_code,
            conn,
            "join",
            sd.get("left_table", ""),
            sd.get("right_table", ""),
            sd.get("left_column", ""),
            sd.get("right_column", ""),
            sd.get("joinsql", ""),
        ])
    elif record_type == "table":
        # agent1 stores columns in metadata["columns"], NOT in structureddata["columns"].
        # Prefer metadata.columns (sorted for key stability); fall back to structureddata.columns
        # for any records that were stored differently.
        metadata_cols = sorted(record.get("metadata", {}).get("columns", []))
        sd_cols = sorted(sd.get("columns", []))
        col_list = metadata_cols or sd_cols
        key = "|".join([
            company_code,
            conn,
            "table",
            sd.get("tablename", ""),
            ",".join(col_list),
        ])
        # DEBUG: Log the hash key for table records to kb_run_logs.txt
        if kb_run_logger:
            table_name = sd.get("tablename", "?")
            col_str = ",".join(col_list) if col_list else "(no columns)"
            point_hash = hashlib.md5(key.encode()).hexdigest()
            kb_run_logger.debug(
                f"[HASH_DEBUG] TABLE: tablename={table_name}  columns={col_str}  "
                f"key={key}  hash={point_hash}"
            )
    else:
        key = "|".join([
            company_code,
            conn,
            record.get("type", ""),
            sd.get("table", record.get("table", "")),
            sd.get("column", record.get("column", "")),
            sd.get("operator", record.get("operator", "")),
            str(sd.get("values", sd.get("bound", ""))),
            (sd.get("metric_name") or sd.get("output_column") or sd.get("description") or "")[:120],
        ])
    return hashlib.md5(key.encode()).hexdigest()


def get_kb_collection_name(company_code: str, connection_id: Any) -> str:
    """Generate connection-scoped KB collection name."""
    cc = _sanitize_collection_segment(company_code)
    conn = _sanitize_collection_segment(_require_connection_id(connection_id))
    return f"knowledge_base_{cc}_{conn}"


def get_kb_values_collection_name(company_code: str, connection_id: Any) -> str:
    """Collection name for the row-value grounding index (entity/value retrieval).

    Deliberately separate from get_kb_collection_name — distinct vector semantics
    (row values, not schema descriptions) and a distinct lifecycle (row values can
    be resampled/rebuilt independently of the schema-metadata collection). Keeping
    them apart means a bad/partial value-ingestion run can never corrupt or require
    touching the existing, working schema-metadata collection.
    """
    cc = _sanitize_collection_segment(company_code)
    conn = _sanitize_collection_segment(_require_connection_id(connection_id))
    return f"kb_values_{cc}_{conn}"

VECTOR_SIZE = 768
BATCH_SIZE = 100
SPARSE_VECTOR_SIZE = 768  # Max sparse vector dimensions

# All record types now receive real Gemini embeddings — table/column/join included.
# Scroll retrieval via metadata filters still works regardless of vector quality.
_SCROLL_ONLY_TYPES: set = set()

import math as _math
_UNIT_VEC: list[float] = [1.0 / _math.sqrt(VECTOR_SIZE)] * VECTOR_SIZE
# Semaphore caps concurrent in-flight batches; the Redis rate limiter is the real throttle.
MAX_CONCURRENT_EMBED_BATCHES = 3

# Redis-backed cross-process rate limiter (shared with vector_db.py and worker container).
from services.embed_rate_limiter import async_acquire_embed_quota as _acquire_embed_quota

# ---------------------------------------------------------------------------
# Singleton clients — Qdrant embedded mode allows only ONE instance per path
# ---------------------------------------------------------------------------

_sync_client: Optional[Any] = None
_async_client: Optional[Any] = None


def reset_qdrant_clients() -> None:
    """Forget process-local clients between event loops or configuration changes."""
    global _sync_client, _async_client
    sync_client = _sync_client
    _sync_client = None
    _async_client = None
    close = getattr(sync_client, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            logger.debug("KB Qdrant sync client close failed", exc_info=True)


def _get_qdrant_config() -> tuple[str, str, Optional[str]]:
    try:
        from config.settings import QDRANT_API_KEY, QDRANT_MODE, QDRANT_URL
        return (
            str(QDRANT_MODE or "remote").strip().lower(),
            QDRANT_URL or "",
            QDRANT_API_KEY,
        )
    except Exception:
        return "remote", "", None


def _get_qdrant_url() -> str:
    """Return configured Qdrant URL (empty string for local/in-memory mode)."""
    _, qdrant_url, _ = _get_qdrant_config()
    return qdrant_url


def _qdrant_timeout():
    """HTTP timeout for Qdrant calls, with a *bounded connect* phase.

    See `knowledge_base.storage.qdrant_timeouts.qdrant_timeout`.
    """
    from knowledge_base.storage.qdrant_timeouts import qdrant_timeout

    return qdrant_timeout()


def get_qdrant_client():
    """Get singleton sync Qdrant client."""
    global _sync_client
    if _sync_client is None:
        qdrant_mode, qdrant_url, qdrant_api_key = _get_qdrant_config()
        if qdrant_mode == "remote":
            if not qdrant_url:
                raise RuntimeError("QDRANT_URL is required when QDRANT_MODE=remote")
            try:
                client = QdrantClient(
                    url=qdrant_url,
                    api_key=qdrant_api_key,
                    timeout=_qdrant_timeout(),
                )
                client.get_collections()  # connectivity check
                logger.info("KB Qdrant (sync): connected to %s", qdrant_url)
                _sync_client = client
            except Exception as exc:
                logger.error(
                    "KB Qdrant (sync): %s unreachable (%s); failing connection",
                    qdrant_url, exc,
                )
                raise RuntimeError(
                    f"KB Qdrant (sync): {qdrant_url} unreachable ({exc})"
                ) from exc
        elif qdrant_mode in {"memory", "in-memory"}:
            logger.info("KB Qdrant (sync): using in-memory mode")
            _sync_client = QdrantClient(":memory:")
        else:
            raise RuntimeError(f"Unsupported QDRANT_MODE={qdrant_mode!r}")
    return _sync_client


async def get_qdrant_client_async():
    """Get singleton async Qdrant client."""
    global _async_client
    if _async_client is None:
        qdrant_mode, qdrant_url, qdrant_api_key = _get_qdrant_config()
        if qdrant_mode == "remote":
            if not qdrant_url:
                raise RuntimeError("QDRANT_URL is required when QDRANT_MODE=remote")
            try:
                client = AsyncQdrantClient(
                    url=qdrant_url,
                    api_key=qdrant_api_key,
                    timeout=_qdrant_timeout(),
                )
                await client.get_collections()  # connectivity check
                logger.info("KB Qdrant (async): connected to %s", qdrant_url)
                _async_client = client
            except Exception as exc:
                logger.error(
                    "KB Qdrant (async): %s unreachable (%s); failing connection",
                    qdrant_url, exc,
                )
                raise RuntimeError(
                    f"KB Qdrant (async): {qdrant_url} unreachable ({exc})"
                ) from exc
        elif qdrant_mode in {"memory", "in-memory"}:
            logger.info("KB Qdrant (async): using in-memory mode")
            _async_client = AsyncQdrantClient(":memory:")
        else:
            raise RuntimeError(f"Unsupported QDRANT_MODE={qdrant_mode!r}")
    return _async_client


async def init_kb_collection(company_code: str, connection_id: Any) -> None:
    """Ensures KB collection exists with proper vector configuration (dense + sparse).

    If the collection already exists AND has the correct sparse vector config, it is
    left untouched — pipeline re-runs upsert over existing points in place.

    If the collection exists but is missing the sparse vector config (created before
    sparse support was added), it is deleted and recreated so that upserts with sparse
    vectors don't fail with a schema-mismatch ResponseHandlingException.
    """
    client = await get_qdrant_client_async()
    collection_name = get_kb_collection_name(company_code, connection_id)

    logger.info("[COLLECTION] Starting collection initialization...")

    if await client.collection_exists(collection_name):
        # Verify the collection has the sparse vector config we need.
        try:
            info = await client.get_collection(collection_name)
            sparse_cfg = getattr(info.config.params, "sparse_vectors", None) or {}
            has_sparse = "sparse" in sparse_cfg
        except Exception as check_err:
            logger.warning("[COLLECTION] Could not inspect collection config (%s) — will recreate", check_err)
            has_sparse = False

        if has_sparse:
            logger.info(
                "[COLLECTION] Collection %s already exists with correct dense+sparse config — skipping creation",
                collection_name,
            )
            await _ensure_payload_indexes(client, collection_name)
            return

        # Missing sparse config — disallow automatic destructive deletion in indexing worker.
        logger.warning(
            "[COLLECTION] Collection %s exists but is missing sparse vector config. Automatic deletion in worker is disabled.",
            collection_name,
        )
        raise CollectionSchemaMigrationRequired(
            f"Collection '{collection_name}' exists but lacks required sparse vector configuration. "
            "Deleting live collections inside an indexing worker is forbidden; perform an explicit collection migration."
        )

    logger.info(f"[COLLECTION] Creating new collection: {collection_name}")
    try:
        await client.create_collection(
            collection_name=collection_name,
            vectors_config={
                "dense": VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE)
            },
            sparse_vectors_config={
                "sparse": SparseVectorParams()
            }
        )
        if await client.collection_exists(collection_name):
            logger.info(f"[COLLECTION] ✓ Collection {collection_name} created and ready")
        else:
            raise RuntimeError(f"Collection {collection_name} was not created")
    except Exception as e:
        logger.error(f"[COLLECTION] ✗ Collection creation failed: {e}")
        raise RuntimeError(f"Qdrant collection creation failed: {e}")

    await _ensure_payload_indexes(client, collection_name)


async def _ensure_payload_indexes(client: AsyncQdrantClient, collection_name: str) -> None:
    """Create payload indexes for frequently-filtered fields. Idempotent — safe to call on existing collections."""
    _KEYWORD_FIELDS = (
        "company_code",
        "type",
        "status",
        "tables",
        "columns",
        "canonicalkey",
        "record_key",
        "version",
    )
    for field in _KEYWORD_FIELDS:
        try:
            await client.create_payload_index(
                collection_name=collection_name,
                field_name=field,
                field_schema=PayloadSchemaType.KEYWORD,
            )
            logger.info("[COLLECTION] Payload index ensured: %s.%s", collection_name, field)
        except Exception as e:
            logger.warning("[COLLECTION] Could not create payload index for %s.%s: %s", collection_name, field, e)

    try:
        await client.create_payload_index(
            collection_name=collection_name,
            field_name="connection_id",
            field_schema=PayloadSchemaType.INTEGER,
        )
        logger.info("[COLLECTION] Payload index ensured: %s.connection_id", collection_name)
    except Exception as e:
        logger.warning("[COLLECTION] Could not create payload index for %s.connection_id: %s", collection_name, e)



async def get_gemini_embeddings(
    texts: List[str],
    progress_callback: Optional[Any] = None,
    kb_run_logger: Optional[Any] = None,
) -> List[List[float]]:
    """
    Fetches embeddings from Google's Gemini API with rate-limit-aware concurrency.
    Batches are processed with a semaphore (MAX_CONCURRENT_EMBED_BATCHES) and a proactive
    sliding-window rate limiter (_acquire_embed_quota) to stay under the 3000 texts/min quota.
    429 errors are also caught and retried as a backstop.
    """
    if not texts:
        return []
    
    try:
        from services.runtime_settings import get_gemini_api_key
        from google import genai
        from google.genai import types
    except ImportError as e:
        logger.error(f"Failed to import Gemini dependencies: {e}")
        raise
    
    api_key = get_gemini_api_key()
    if not api_key:
        raise ValueError("GEMINI_API_KEY is not configured in superadmin runtime settings.")
    
    client = genai.Client(api_key=api_key)
    batches = [texts[i:i + BATCH_SIZE] for i in range(0, len(texts), BATCH_SIZE)]
    total_batches = len(batches)

    def _parse_retry_delay(error_str: str, default: float = 30.0) -> float:
        """Extract the retry-after seconds from a Gemini 429 error message."""
        match = re.search(r'retry in (\d+\.?\d*)s', error_str, re.IGNORECASE)
        if match:
            return float(match.group(1)) + 1.0  # +1s buffer
        return default

    def _kblog(msg: str, level: str = "info") -> None:
        """Write to both module logger and kb_run_logger (if provided)."""
        getattr(logger, level)(msg)
        if kb_run_logger:
            getattr(kb_run_logger, level)(msg)

    async def _embed_batch(batch_idx: int, batch: List[str]) -> List[List[float]]:
        max_retries = 3
        for attempt in range(max_retries + 1):
            try:
                _kblog(f"[GEMINI] Batch {batch_idx + 1}/{total_batches} — attempt {attempt + 1}/{max_retries + 1}  texts={len(batch)}")
                # Gemini SDK is sync — run in executor to avoid blocking event loop
                loop = asyncio.get_event_loop()
                response = await loop.run_in_executor(
                    None,
                    lambda: client.models.embed_content(
                        model="gemini-embedding-001",
                        contents=batch,
                        config=types.EmbedContentConfig(
                            task_type="RETRIEVAL_DOCUMENT",
                            output_dimensionality=VECTOR_SIZE
                        )
                    )
                )
                result = [emb.values for emb in response.embeddings]
                _kblog(f"[GEMINI] ✓ Batch {batch_idx + 1}/{total_batches} done — {len(result)} vectors returned")
                return result
            except Exception as e:
                error_str = str(e)
                billing_blocked = any(
                    marker in error_str.lower()
                    for marker in ("prepayment credits", "billing", "credits depleted")
                )
                if not billing_blocked and ("429" in error_str or "RESOURCE_EXHAUSTED" in error_str) and attempt < max_retries:
                    wait_time = _parse_retry_delay(error_str, default=2 ** (attempt + 1))
                    _kblog(f"[GEMINI] Rate-limit on batch {batch_idx + 1} (attempt {attempt + 1}): sleeping {wait_time:.1f}s — {error_str[:200]}", "warning")
                    await asyncio.sleep(wait_time)
                else:
                    _kblog(f"[GEMINI] ✗ Fatal error on batch {batch_idx + 1} (attempt {attempt + 1}): {type(e).__name__}: {e}", "error")
                    raise
        return []

    # Semaphore caps concurrent in-flight calls; _acquire_embed_quota does the real throttling.
    sem = asyncio.Semaphore(MAX_CONCURRENT_EMBED_BATCHES)
    done_counter = [0]

    async def _embed_batch_with_sem(batch_idx: int, batch: List[str]) -> List[List[float]]:
        try:
            async with sem:
                await _acquire_embed_quota(len(batch))  # proactive throttle — sleep before, not after
                return await _embed_batch(batch_idx, batch)
        finally:
            done_counter[0] += 1
            if progress_callback:
                try:
                    await progress_callback({
                        "event": "agent_progress",
                        "agent": "gemini_embed",
                        "batch_done": done_counter[0],
                        "batch_total": total_batches,
                    })
                except Exception:
                    logger.debug("[GEMINI] progress callback failed", exc_info=True)

    batch_results = await asyncio.gather(*[_embed_batch_with_sem(i, b) for i, b in enumerate(batches)])
    
    all_embeddings = []
    for result in batch_results:
        all_embeddings.extend(result)
    
    logger.info(f"[GEMINI] ✓ All {len(all_embeddings)} embeddings created successfully")
    return all_embeddings


# BM25 singleton — lazy-initialized on first call
_bm25_model = None


def _get_bm25_model():
    """Get or initialize the BM25 sparse embedding model from fastembed."""
    global _bm25_model
    if _bm25_model is None:
        try:
            from fastembed import SparseTextEmbedding
            logger.info("[SPARSE] Initializing BM25 model from fastembed...")
            _bm25_model = SparseTextEmbedding(model_name="Qdrant/bm25")
            logger.info("[SPARSE] ✓ BM25 model initialized")
        except ImportError as e:
            logger.error(f"[SPARSE] ✗ Failed to import fastembed: {e}")
            raise
    return _bm25_model


def create_sparse_vectors_batch(texts: List[str]) -> List[SparseVector]:
    """
    Creates BM25 sparse vectors for a batch of texts using fastembed.
    """
    if not texts:
        return []

    try:
        model = _get_bm25_model()
        results = list(model.embed(texts))
        sparse_vecs = []
        for res in results:
            sparse_vecs.append(SparseVector(indices=list(res.indices), values=list(res.values)))
        return sparse_vecs
    except Exception as e:
        logger.error(f"[SPARSE] ✗ Failed to create BM25 sparse vectors batch: {e}")
        return [SparseVector(indices=[], values=[]) for _ in texts]


def create_sparse_vector(text: str) -> SparseVector:
    """
    Creates a sparse vector from text using true BM25 algorithm via fastembed.
    
    Uses Qdrant's BM25 model for industry-standard keyword search.
    
    Args:
        text: Text to embed
    
    Returns:
        SparseVector with BM25 indices and scores
    """
    if not text or not text.strip():
        return SparseVector(indices=[], values=[])
    vecs = create_sparse_vectors_batch([text])
    return vecs[0] if vecs else SparseVector(indices=[], values=[])



def kb_record_to_qdrant_payload(
    record: Dict[str, Any],
    company_code: str,
    connection_id: Any,
) -> Dict[str, Any]:
    """
    Converts a KB record to a Qdrant payload with FULL structureddata.

    Stores complete structureddata for comprehensive search.
    Enables full knowledge access without needing to reference kboutput.json.
    """
    metadata = record.get("metadata", {})
    structureddata = record.get("structureddata") or {}

    # Records from Agent 1 (tables) store their data at the top level — no "structureddata" key.
    # Records from Agent 3 (joins) and later agents nest data inside "structureddata".
    # Normalise: when structureddata is absent, promote all meaningful top-level fields into it
    # so that kb_adapter.py can always read uniformly from payload["structureddata"].
    _NOISE_KEYS = {
        "metadata", "embedding_text", "version", "sourceagent", "type", "id",
        "status", "confidence",
    }
    if not structureddata:
        structureddata = {k: v for k, v in record.items() if k not in _NOISE_KEYS}

    # Normalize agent1 table records: flatten structureddata.annotations.businesspurpose
    # → structureddata.business_purpose so kb_adapter can read it with a flat key.
    if record.get("type") == "table" and not structureddata.get("business_purpose"):
        annotations = structureddata.get("annotations") or {}
        bp = annotations.get("businesspurpose", "")
        if bp:
            structureddata["business_purpose"] = bp

    _tables = metadata.get("tables", [])
    # Defensive fallback for column records stored without proper metadata (pre-fix pipeline runs):
    # derive the parent table from structureddata.table or top-level "table" field.
    if not _tables and record.get("type") == "column":
        _table_name = structureddata.get("table") or record.get("table")
        if _table_name:
            _tables = [_table_name]

    # Base payload with all essential fields + full structureddata
    payload = {
        "id": record.get("id"),
        "type": record.get("type"),
        "company_code": company_code,
        "connection_id": connection_id_payload_value(connection_id),
        "version": record.get("version", 1),
        "sourceagent": record.get("sourceagent"),
        "confidence": record.get("confidence", 0.0),
        "is_mandatory": bool(structureddata.get("is_mandatory_filter", False)),
        "status": "accepted",
        "tags": metadata.get("tags", []) or (["column"] if record.get("type") == "column" else []),
        "tables": _tables,
        "columns": metadata.get("columns", []),
        # Universal record fields — all preserved for downstream consumers (HITL, UI, etc.)
        "embeddingtext": record.get("embeddingtext") or record.get("embedding_text", ""),
        "createdat": record.get("createdat", ""),
        "error": record.get("error"),
        "inputhash": record.get("inputhash", ""),
        "fallbackused": record.get("fallbackused", False),
        "reviewrequired": record.get("reviewrequired", False),
        "canonicalkey": record.get("canonicalkey"),
        "validatedby": record.get("validatedby"),
        "rejectionreason": record.get("rejectionreason"),
        "reviewreason": record.get("reviewreason"),
        "origin": record.get("origin"),
        "evidence": record.get("evidence", []),
        # ← FULL structureddata (main source of knowledge)
        "structureddata": structureddata,
    }

    return payload


async def store_kb_records(
    records: List[Dict[str, Any]],
    company_code: str,
    connection_id: Any,
    progress_callback: Optional[Any] = None,
    kb_run_logger: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Embeds and stores KB records in Qdrant collection with both dense and sparse vectors.
    Async: Gemini batches run in parallel, Qdrant upserts use AsyncQdrantClient.

    Args:
        records: KB records from the pipeline knowledgebase.
        company_code: Company identifier used for collection naming.
        connection_id: Connection identifier — required for collection scoping.
        progress_callback: Optional async callback for SSE progress events.
        kb_run_logger: Optional logger that writes to KB_run_logs.txt. When provided,
            every step (connection, embedding, upsert batch, stats) is mirrored there.
    """
    import traceback

    def _kblog(msg: str, level: str = "info") -> None:
        """Write to both the module logger and kb_run_logger (KB_run_logs.txt)."""
        getattr(logger, level)(msg)
        if kb_run_logger:
            getattr(kb_run_logger, level)(msg)

    sep = "=" * 80
    _kblog(sep)
    _kblog("QDRANT STORAGE PHASE STARTED")
    _kblog(sep)

    if not records:
        _kblog("[STORAGE] No KB records to store — skipping Qdrant phase.", "warning")
        return {"total_records": 0, "stored_records": 0, "failed_records": 0, "errors": [], "stored_pairs": []}

    # ── Record inventory ────────────────────────────────────────────────────
    _kblog(f"[STORAGE] Total records received: {len(records)}")
    type_counts: Dict[str, int] = {}
    for record in records:
        rtype = record.get("type", "unknown")
        type_counts[rtype] = type_counts.get(rtype, 0) + 1
    _kblog("[STORAGE] Record breakdown by type:")
    for rtype, count in sorted(type_counts.items()):
        _kblog(f"[STORAGE]   {rtype:<20}: {count}")

    # ── Qdrant connection ────────────────────────────────────────────────────
    qdrant_url = _get_qdrant_url()
    _kblog(f"[STORAGE] Qdrant target URL  : {qdrant_url or '(in-memory fallback)'}")
    _require_connection_id(connection_id)
    collection_name = get_kb_collection_name(company_code, connection_id)
    _kblog(f"[STORAGE] Target collection  : {collection_name}")

    # ── Collection initialisation ────────────────────────────────────────────
    _kblog("[STORAGE] Ensuring collection exists with correct dense+sparse schema...")
    try:
        await init_kb_collection(company_code, connection_id)
        _kblog(f"[STORAGE] ✓ Collection '{collection_name}' ready")
    except Exception as _init_err:
        _kblog(f"[STORAGE] ✗ Collection init failed: {type(_init_err).__name__}: {_init_err}", "error")
        _kblog(f"[STORAGE] Traceback:\n{traceback.format_exc()}", "error")
        return {"total_records": len(records), "stored_records": 0, "failed_records": len(records),
                "errors": [f"Collection init failed: {_init_err}"]}

    # Verify collection is actually reachable after init
    try:
        client = await get_qdrant_client_async()
        pre_stats = await get_kb_collection_stats(company_code, connection_id)
        _kblog(f"[STORAGE] Collection pre-run stats: points_count={pre_stats.get('points_count', '?')}  status={pre_stats.get('status', '?')}")
    except Exception as _stat_err:
        _kblog(f"[STORAGE] ⚠ Could not fetch pre-run stats (non-fatal): {_stat_err}", "warning")
        client = await get_qdrant_client_async()

    # ── Embedding text preparation ───────────────────────────────────────────
    embedding_texts = []
    for record in records:
        embedding_text = record.get("embeddingtext", "")
        if not embedding_text:
            embedding_text = f"{record.get('type', 'unknown')} record {record.get('id', 'unknown')}"
        embedding_texts.append(embedding_text)

    semantic_indices = [
        i for i, r in enumerate(records)
        if r.get("type") not in _SCROLL_ONLY_TYPES
    ]
    _kblog(
        f"[STORAGE] Dense embedding scope : {len(semantic_indices)}/{len(records)} records"
        f" (scroll-only types: {_SCROLL_ONLY_TYPES or 'none'})"
    )

    # Pre-fill unit vectors; override for semantic records below.
    dense_embeddings: list[list[float]] = [_UNIT_VEC] * len(records)

    # ── Gemini dense embeddings ──────────────────────────────────────────────
    if semantic_indices:
        semantic_texts = [embedding_texts[i] for i in semantic_indices]
        n_batches = (len(semantic_texts) + BATCH_SIZE - 1) // BATCH_SIZE
        _kblog(
            f"[STORAGE] Starting Gemini embedding: {len(semantic_texts)} texts"
            f" → {n_batches} batch(es) of up to {BATCH_SIZE}  (max_concurrent={MAX_CONCURRENT_EMBED_BATCHES})"
        )
        try:
            semantic_embs = await get_gemini_embeddings(
                semantic_texts,
                progress_callback=progress_callback,
                kb_run_logger=kb_run_logger,
            )
            for idx, emb in zip(semantic_indices, semantic_embs):
                dense_embeddings[idx] = emb
            _kblog(f"[STORAGE] ✓ Gemini embedding complete: {len(semantic_embs)} vectors created")
        except Exception as e:
            _kblog(
                f"[STORAGE] ✗ Gemini embedding FAILED after all retries — "
                f"{type(e).__name__}: {e}  — pipeline will be marked failed",
                "error",
            )
            _kblog(f"[STORAGE] Traceback:\n{traceback.format_exc()}", "error")
            raise GeminiEmbeddingFatalError(
                f"Gemini embedding failed after all retries: {type(e).__name__}: {e}"
            ) from e
    else:
        _kblog("[STORAGE] No records require Gemini embedding — skipping embedding call.")

    # ── Sparse (BM25) vectors ────────────────────────────────────────────────
    _kblog(f"[STORAGE] Creating BM25 sparse vectors for {len(records)} records...")
    try:
        sparse_vectors = [create_sparse_vector(text) for text in embedding_texts]
        _kblog(f"[STORAGE] ✓ Sparse vectors created: {len(sparse_vectors)}")
    except Exception as _sv_err:
        _kblog(f"[STORAGE] ✗ Sparse vector creation failed: {_sv_err} — using empty sparse vectors", "error")
        from qdrant_client.models import SparseVector as _SV
        sparse_vectors = [_SV(indices=[], values=[]) for _ in records]

    # ── Point conversion ─────────────────────────────────────────────────────
    _kblog(f"[STORAGE] Converting {len(records)} records to Qdrant PointStructs...")
    points = []
    errors = []
    conversion_errors: List[str] = []
    stored_pairs: List[tuple] = []   # (record, point_id) — for doc_record_map tracking
    for i, record in enumerate(records):
        try:
            payload = kb_record_to_qdrant_payload(record, company_code, connection_id)
            point_id = _stable_point_id(company_code, connection_id, record, kb_run_logger)
            point = PointStruct(
                id=point_id,
                vector={"dense": dense_embeddings[i], "sparse": sparse_vectors[i]},
                payload=payload,
            )
            points.append(point)
            stored_pairs.append((record, point_id))
            
            # DEBUG: Log table annotations with their hash IDs
            if record.get("type") == "table":
                table_name = record.get("structureddata", {}).get("tablename", "?")
                columns = record.get("structureddata", {}).get("columns", [])
                col_str = ",".join(columns) if columns else "(no columns)"
                _kblog(
                    f"[STORAGE] [TABLE ANNOTATION] tablename={table_name}  "
                    f"columns={col_str}  "
                    f"point_id={point_id}  "
                    f"record_id={record.get('id', '?')}"
                )
        except Exception as e:
            error_msg = (
                f"Record[{i}] id={record.get('id', '?')} type={record.get('type', '?')}"
                f" → conversion error: {type(e).__name__}: {e}"
            )
            _kblog(f"[STORAGE] ✗ {error_msg}", "error")
            errors.append(error_msg)
            conversion_errors.append(error_msg)

    _kblog(
        f"[STORAGE] Point conversion complete: {len(points)} valid  |  {len(errors)} failed"
    )
    if conversion_errors:
        _kblog(f"[STORAGE] Conversion errors ({len(conversion_errors)} total):", "warning")
        for ce in conversion_errors:
            _kblog(f"[STORAGE]   • {ce}", "warning")

    # ── Hash collision detection ─────────────────────────────────────────────
    # Build a map: point_id → list of (index, record_type, record_id) so we can
    # report which records share an ID.  Only the LAST entry per ID survives upsert.
    _id_to_records = {}
    for _ci, _pt in enumerate(points):
        _pid = str(_pt.id)
        _rec = records[_ci] if _ci < len(records) else {}
        _id_to_records.setdefault(_pid, []).append(
            (_ci, _rec.get("type", "?"), _rec.get("id", "?"))
        )

    _total_pts   = len(points)
    _unique_ids  = len(_id_to_records)
    _collisions  = _total_pts - _unique_ids

    _kblog(f"[STORAGE] HASH ANALYSIS — total_points={_total_pts}  unique_ids={_unique_ids}  collisions={_collisions}")

    # Per-type breakdown: how many points vs how many unique IDs per type
    _type_total  = {}
    _type_unique = {}
    for _pid, _entries in _id_to_records.items():
        _rtype = _entries[0][2]  # first entry's type (doesn't matter, just for grouping)
        _rtype = _entries[0][1]
        _type_unique[_rtype] = _type_unique.get(_rtype, 0) + 1
    for _ci, _pt in enumerate(points):
        _rtype = (records[_ci] if _ci < len(records) else {}).get("type", "?")
        _type_total[_rtype] = _type_total.get(_rtype, 0) + 1
    _kblog("[STORAGE] HASH ANALYSIS per type (total → unique_ids):")
    for _rtype in sorted(set(list(_type_total.keys()) + list(_type_unique.keys()))):
        _tot = _type_total.get(_rtype, 0)
        _unq = _type_unique.get(_rtype, 0)
        _lost = _tot - _unq
        _kblog(f"[STORAGE]   {_rtype:<20}  total={_tot}  unique={_unq}  lost={_lost}")

    # Log each collision group (records that share the same point_id)
    _colliding_groups = {_pid: _e for _pid, _e in _id_to_records.items() if len(_e) > 1}
    if _colliding_groups:
        _kblog(f"[STORAGE] COLLISION DETAILS — {len(_colliding_groups)} point_ids shared by multiple records:", "warning")
        for _pid, _entries in list(_colliding_groups.items())[:20]:  # cap at 20
            _desc = "  |  ".join(f"type={t} id={rid}" for _, t, rid in _entries)
            _kblog(f"[STORAGE]   point_id={_pid}  records=[{_desc}]", "warning")
        if len(_colliding_groups) > 20:
            _kblog(f"[STORAGE]   ... and {len(_colliding_groups) - 20} more collision groups", "warning")
    else:
        _kblog("[STORAGE] No hash collisions — every record has a unique point ID.")

    # ── Qdrant upsert ────────────────────────────────────────────────────────
    stored_count = 0
    if points:
        batch_size = 500
        total_upsert_batches = (len(points) + batch_size - 1) // batch_size
        _kblog(
            f"[STORAGE] Starting Qdrant upsert: {len(points)} points"
            f" → {total_upsert_batches} batch(es) of up to {batch_size}"
            f"  collection='{collection_name}'"
        )
        done = 0
        upsert_failed = False
        for batch_idx in range(0, len(points), batch_size):
            batch = points[batch_idx : batch_idx + batch_size]
            batch_num = batch_idx // batch_size + 1
            _kblog(
                f"[STORAGE]   → Upsert batch {batch_num}/{total_upsert_batches}"
                f" ({len(batch)} points, ids[0]={batch[0].id})"
            )
            try:
                await client.upsert(collection_name=collection_name, points=batch)
                await asyncio.sleep(0.05)
                stored_count += len(batch)
                done += 1
                _kblog(
                    f"[STORAGE]   ✓ Batch {batch_num}/{total_upsert_batches} upserted OK"
                    f" (running total stored: {stored_count})"
                )
            except Exception as e:
                # ResponseHandlingException wraps the HTTP error in e.source
                source = getattr(e, "source", None)
                source_detail = repr(source) if source is not None else "(no source attr)"
                error_msg = (
                    f"Upsert batch {batch_num}/{total_upsert_batches} FAILED"
                    f" — {type(e).__name__}: {e}  |  source: {source_detail}"
                )
                _kblog(f"[STORAGE] ✗ {error_msg}", "error")
                _kblog(f"[STORAGE] Full traceback:\n{traceback.format_exc()}", "error")
                errors.append(error_msg)
                upsert_failed = True
                # Continue trying remaining batches rather than aborting entirely

            if progress_callback:
                try:
                    await progress_callback({
                        "event": "agent_progress",
                        "agent": "qdrant_upsert",
                        "batch_done": done,
                        "batch_total": total_upsert_batches,
                    })
                except Exception:
                    logger.debug("[STORAGE] progress callback failed", exc_info=True)

        if upsert_failed:
            _kblog(
                f"[STORAGE] ✗ Upsert phase finished with errors:"
                f" {stored_count}/{len(points)} points successfully stored",
                "error",
            )
        else:
            _kblog(f"[STORAGE] ✓ All {stored_count} points upserted successfully to '{collection_name}'")
    else:
        _kblog("[STORAGE] ⚠ No valid points to upsert — all records failed conversion.", "warning")

    # ── Post-upsert collection stats ─────────────────────────────────────────
    try:
        stats = await get_kb_collection_stats(company_code, connection_id)
        _kblog(
            f"[STORAGE] Post-upsert collection stats:"
            f" points_count={stats.get('points_count', '?')}"
            f"  status={stats.get('status', '?')}"
            f"  collection='{stats.get('collection_name', collection_name)}'"
        )
    except Exception as e:
        _kblog(f"[STORAGE] ⚠ Could not fetch post-upsert stats (non-fatal): {e}", "warning")

    failed_count = len(records) - stored_count
    _kblog(sep)
    _kblog(
        f"QDRANT STORAGE PHASE COMPLETE"
        f"  total={len(records)}  stored={stored_count}  failed={failed_count}"
        f"  conversion_errors={len(conversion_errors)}"
    )
    _kblog(sep)

    return {
        "total_records": len(records),
        "stored_records": stored_count,
        "failed_records": failed_count,
        "errors": errors,
        "stored_pairs": stored_pairs,   # List[Tuple[record_dict, point_id_str]] for doc_record_map
    }


async def search_kb_records(
    query: str,
    company_code: str,
    connection_id: Any,
    top_k: int = 5,
    record_type: Optional[str] = None,
    filters: Optional[Dict[str, Any]] = None,
    use_sparse: bool = True
) -> List[Dict[str, Any]]:
    """Searches KB records via semantic similarity (dense) and/or keyword matching (sparse)."""
    if not query.strip():
        return []
    
    collection_name = get_kb_collection_name(company_code, connection_id)
    try:
        from services.runtime_settings import get_gemini_api_key
        from google import genai
        from google.genai import types
    except ImportError as e:
        logger.error(f"Failed to import Gemini dependencies: {e}")
        return []
    
    api_key = get_gemini_api_key()
    if not api_key:
        logger.error("GEMINI_API_KEY not configured for KB search.")
        return []
    
    try:
        client_genai = genai.Client(api_key=api_key)
        loop = asyncio.get_event_loop()
        response = await loop.run_in_executor(
            None,
            lambda: client_genai.models.embed_content(
                model="gemini-embedding-001",
                contents=query,
                config=types.EmbedContentConfig(
                    task_type="RETRIEVAL_QUERY",
                    output_dimensionality=VECTOR_SIZE
                )
            )
        )
        query_vector = response.embeddings[0].values
    except Exception as e:
        logger.error(f"Failed to embed search query: {e}")
        return []
    
    filter_conditions = [
        FieldCondition(key="company_code", match=MatchValue(value=company_code)),
        connection_id_match_filter(connection_id),
    ]
    if record_type:
        filter_conditions.append(FieldCondition(key="type", match=MatchValue(value=record_type)))
    if filters:
        for key, value in filters.items():
            if key == "confidence_min":
                filter_conditions.append(FieldCondition(key="confidence", range=Range(gte=float(value))))
            else:
                filter_conditions.append(FieldCondition(key=key, match=MatchValue(value=value)))
    
    query_filter = Filter(must=filter_conditions) if filter_conditions else None
    
    try:
        qdrant_client = await get_qdrant_client_async()
        
        query_response = await qdrant_client.query_points(
            collection_name=collection_name,
            query=query_vector,
            query_filter=query_filter,
            limit=top_k
        )
        
        results = []
        for hit in query_response.points:
            results.append({
                "id": hit.payload.get("id"),
                "type": hit.payload.get("type"),
                "sourceagent": hit.payload.get("sourceagent"),
                "confidence": hit.payload.get("confidence"),
                "score": hit.score,
                "search_type": "dense",
                "payload": hit.payload
            })
        
        if use_sparse:
            query_sparse = create_sparse_vector(query)
            sparse_response = await qdrant_client.query_points(
                collection_name=collection_name,
                query=query_sparse,
                query_filter=query_filter,
                limit=top_k
            )
            dense_ids = {r["id"] for r in results}
            for hit in sparse_response.points:
                if hit.payload.get("id") not in dense_ids:
                    results.append({
                        "id": hit.payload.get("id"),
                        "type": hit.payload.get("type"),
                        "sourceagent": hit.payload.get("sourceagent"),
                        "confidence": hit.payload.get("confidence"),
                        "score": hit.score,
                        "search_type": "sparse",
                        "payload": hit.payload
                    })
        
        logger.info(f"[SEARCH] Found {len(results)} results")
        return results
    except Exception as e:
        logger.error(f"KB search failed: {e}")
        return []


async def clear_kb_collection(company_code: str, connection_id: Any) -> None:
    """Clears all records from the KB collection."""
    try:
        client = await get_qdrant_client_async()
        collection_name = get_kb_collection_name(company_code, connection_id)
        await client.delete_collection(collection_name=collection_name)
        logger.info(f"Cleared Qdrant collection: {collection_name}")
    except Exception as e:
        logger.error(f"Failed to clear KB collection: {e}")


async def get_kb_collection_stats(company_code: str, connection_id: Any) -> Dict[str, Any]:
    """Returns statistics about the KB collection."""
    try:
        client = await get_qdrant_client_async()
        collection_name = get_kb_collection_name(company_code, connection_id)
        collection_info = await client.get_collection(collection_name)
        return {
            "collection_name": collection_name,
            "points_count": collection_info.points_count,
            "status": collection_info.status,
        }
    except Exception as e:
        logger.error(f"Failed to get KB collection stats: {e}")
        return {"error": str(e)}


# ---------------------------------------------------------------------------
# Value grounding collection (kb_values_{company_code}) — isolated from the
# schema-metadata collection above. Dense-only (no sparse/BM25 needed — values
# are matched by embedding similarity, not keyword search).
# ---------------------------------------------------------------------------

async def init_kb_values_collection(company_code: str, connection_id: Any) -> None:
    """Ensures the kb_values collection exists. Left untouched if already present."""
    client = await get_qdrant_client_async()
    collection_name = get_kb_values_collection_name(company_code, connection_id)

    if await client.collection_exists(collection_name):
        await _ensure_value_payload_indexes(client, collection_name)
        return

    logger.info(f"[KB_VALUES] Creating new collection: {collection_name}")
    await client.create_collection(
        collection_name=collection_name,
        vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE),
    )
    await _ensure_value_payload_indexes(client, collection_name)


async def _ensure_value_payload_indexes(client: AsyncQdrantClient, collection_name: str) -> None:
    for field in ("company_code", "connection_id", "table", "column"):
        try:
            await client.create_payload_index(
                collection_name=collection_name,
                field_name=field,
                field_schema=PayloadSchemaType.KEYWORD,
            )
        except Exception as e:
            logger.warning("[KB_VALUES] Could not create payload index for %s.%s: %s", collection_name, field, e)


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _value_point_id(connection_id: str, table: str, column: str, value: str) -> str:
    # connection_id (not company_code) scopes the point ID — two connections under the
    # same company can share a table/column name with unrelated data, and without this
    # they'd silently overwrite each other's sampled values at the same point ID.
    key = "|".join([str(connection_id), table, column, value])
    return hashlib.md5(key.encode()).hexdigest()


async def store_kb_values(
    entries: List[Dict[str, Any]],
    company_code: str,
    connection_id: str,
    progress_callback: Optional[Any] = None,
    source_version: Optional[str] = None,
) -> Dict[str, Any]:
    """Embeds and upserts distinct-value entries into the isolated kb_values collection.

    entries: list of {"table": str, "column": str, "value": str}.
    connection_id: source connection these values were sampled from — scopes the point ID
        and payload so two connections sharing a company_code (and possibly identical
        table/column names) never collide or leak into each other's grounding lookups.
    Deliberately never touches the knowledge_base_{company_code} collection.
    """
    if not entries:
        return {"total": 0, "stored": 0, "failed": 0, "errors": [], "sampled_at": None}

    from knowledge_base.agents.value_fingerprint import compute_column_fingerprints

    await init_kb_values_collection(company_code, connection_id)
    collection_name = get_kb_values_collection_name(company_code, connection_id)
    client = await get_qdrant_client_async()
    sampled_at = _utcnow_iso()
    column_metadata = compute_column_fingerprints(entries)

    texts = [str(e["value"]) for e in entries]
    semantic_texts_batches = [texts[i:i + BATCH_SIZE] for i in range(0, len(texts), BATCH_SIZE)]
    embeddings: List[List[float]] = []
    try:
        for batch in semantic_texts_batches:
            embeddings.extend(await get_gemini_embeddings(batch))
    except Exception as e:
        provider_blocked, retry_after_seconds = classify_embedding_provider_error(e)
        logger.warning(
            "[KB_VALUES] Embedding provider failed retryable=%s retry_after_seconds=%s: %s",
            provider_blocked,
            retry_after_seconds or None,
            e,
        )
        return {
            "total": len(entries),
            "stored": 0,
            "failed": len(entries),
            "errors": [str(e)],
            "sampled_at": sampled_at,
            "provider_status": "provider_blocked" if provider_blocked else "failed",
            "retryable": provider_blocked,
            "retry_after_seconds": retry_after_seconds or None,
        }

    points = []
    for entry, vec in zip(entries, embeddings):
        point_id = _value_point_id(connection_id, entry["table"], entry["column"], entry["value"])
        metadata = column_metadata.get(f"{entry['table']}.{entry['column']}") or {}
        points.append(PointStruct(
            id=point_id,
            vector=vec,
            payload={
                "company_code": company_code,
                "connection_id": str(connection_id),
                "table": entry["table"],
                "column": entry["column"],
                "value": entry["value"],
                "sampled_at": sampled_at,
                "value_count": metadata.get("count"),
                "fingerprint": metadata.get("fingerprint"),
                "source_version": source_version,
            },
        ))

    stored = 0
    errors: List[str] = []
    batch_size = 500
    for i in range(0, len(points), batch_size):
        batch = points[i:i + batch_size]
        try:
            await client.upsert(collection_name=collection_name, points=batch)
            await asyncio.sleep(0.05)
            stored += len(batch)
        except Exception as e:
            errors.append(str(e))
        if progress_callback:
            try:
                await progress_callback({
                    "event": "agent_progress",
                    "agent": "kb_values_upsert",
                    "batch_done": (i // batch_size) + 1,
                    "batch_total": (len(points) + batch_size - 1) // batch_size,
                })
            except Exception:
                logger.debug("[KB_VALUES] progress callback failed", exc_info=True)

    logger.info(
        "[KB_VALUES] stored=%d/%d for collection=%s connection_id=%s "
        "source_version=%s sampled_at=%s tables=%s",
        stored,
        len(entries),
        collection_name,
        connection_id,
        source_version,
        sampled_at,
        sorted({entry["table"] for entry in entries}),
    )
    return {
        "total": len(entries),
        "stored": stored,
        "failed": len(entries) - stored,
        "errors": errors,
        "sampled_at": sampled_at,
    }


async def search_kb_values(
    query_vector: List[float],
    company_code: str,
    connection_id: Any,
    table: Optional[str] = None,
    column: Optional[str] = None,
    top_k: int = 5,
) -> List[Dict[str, Any]]:
    """Dense similarity search over sampled row values, scoped to one connection/table/column."""
    collection_name = get_kb_values_collection_name(company_code, connection_id)
    client = await get_qdrant_client_async()

    conditions = [
        FieldCondition(key="company_code", match=MatchValue(value=company_code)),
        FieldCondition(key="connection_id", match=MatchValue(value=str(_require_connection_id(connection_id)))),
    ]
    if table:
        conditions.append(FieldCondition(key="table", match=MatchValue(value=table)))
    if column:
        conditions.append(FieldCondition(key="column", match=MatchValue(value=column)))

    try:
        if not await client.collection_exists(collection_name):
            return []
        response = await client.query_points(
            collection_name=collection_name,
            query=query_vector,
            query_filter=Filter(must=conditions),
            limit=top_k,
        )
        return [
            {
                "table": hit.payload.get("table"),
                "column": hit.payload.get("column"),
                "value": hit.payload.get("value"),
                "score": hit.score,
            }
            for hit in response.points
        ]
    except Exception as e:
        logger.warning("[KB_VALUES] search failed: %s", e)
        return []


async def _delete_kb_values_by_filter(
    company_code: str,
    connection_id: Any,
    conditions: List[FieldCondition],
    *,
    raise_on_error: bool = False,
) -> int:
    """Shared delete-by-filter helper for the kb_values collection.

    Returns the count of deleted points (best-effort; 0 on failure or missing collection).
    """
    from qdrant_client.models import FilterSelector

    collection_name = get_kb_values_collection_name(company_code, connection_id)
    try:
        client = await get_qdrant_client_async()
        if not await client.collection_exists(collection_name):
            return 0
        delete_filter = Filter(must=conditions)
        count_result = await client.count(collection_name=collection_name, count_filter=delete_filter, exact=True)
        deleted_count = count_result.count if count_result else 0
        await client.delete(collection_name=collection_name, points_selector=FilterSelector(filter=delete_filter))
        logger.info("[KB_VALUES] deleted %d point(s) from %s", deleted_count, collection_name)
        return deleted_count
    except Exception as e:
        logger.error("[KB_VALUES] delete failed for collection=%s: %s", collection_name, e)
        if raise_on_error:
            raise
        return 0


async def delete_kb_values_by_connection(company_code: str, connection_id: str) -> int:
    """Delete every sampled value belonging to one connection.

    Use when a connection is removed/re-pointed at a different database — its sampled
    values must not linger and get matched against a schema that no longer exists.
    """
    return await _delete_kb_values_by_filter(company_code, connection_id, [
        FieldCondition(key="company_code", match=MatchValue(value=company_code)),
        FieldCondition(key="connection_id", match=MatchValue(value=str(connection_id))),
    ])


async def delete_kb_values_by_source_version_strict(
    company_code: str,
    connection_id: Any,
    source_version: str,
) -> int:
    """Delete and verify value points produced by one KB run."""
    from qdrant_client.models import FilterSelector

    collection_name = get_kb_values_collection_name(company_code, connection_id)
    client = await get_qdrant_client_async()
    if not await client.collection_exists(collection_name):
        return 0
    delete_filter = Filter(must=[
        FieldCondition(key="company_code", match=MatchValue(value=company_code)),
        FieldCondition(
            key="connection_id",
            match=MatchValue(value=str(_require_connection_id(connection_id))),
        ),
        FieldCondition(key="source_version", match=MatchValue(value=source_version)),
    ])
    before = await client.count(
        collection_name=collection_name,
        count_filter=delete_filter,
        exact=True,
    )
    await client.delete(
        collection_name=collection_name,
        points_selector=FilterSelector(filter=delete_filter),
        wait=True,
    )
    after = await client.count(
        collection_name=collection_name,
        count_filter=delete_filter,
        exact=True,
    )
    if after and after.count:
        raise RuntimeError(
            f"Qdrant value purge verification failed: {after.count} point(s) remain"
        )
    return int(before.count if before else 0)


async def delete_kb_values_by_table(
    company_code: str,
    connection_id: str,
    table_names: List[str],
    *,
    raise_on_error: bool = False,
) -> int:
    """Delete sampled values for specific tables under one connection.

    Use on ddl_update when a table is dropped, or before a table-scoped resample.
    """
    if not table_names:
        return 0
    from qdrant_client.models import MatchAny
    return await _delete_kb_values_by_filter(company_code, connection_id, [
        FieldCondition(key="company_code", match=MatchValue(value=company_code)),
        FieldCondition(key="connection_id", match=MatchValue(value=str(connection_id))),
        FieldCondition(key="table", match=MatchAny(any=table_names)),
    ], raise_on_error=raise_on_error)


async def delete_kb_values_by_column(
    company_code: str,
    connection_id: str,
    table: str,
    column_names: List[str],
    *,
    raise_on_error: bool = False,
) -> int:
    """Delete sampled values for specific columns of one table under one connection.

    Use on ddl_update when a column is dropped/retyped, or before a column-scoped resample.
    """
    if not column_names:
        return 0
    from qdrant_client.models import MatchAny
    return await _delete_kb_values_by_filter(company_code, connection_id, [
        FieldCondition(key="company_code", match=MatchValue(value=company_code)),
        FieldCondition(key="connection_id", match=MatchValue(value=str(connection_id))),
        FieldCondition(key="table", match=MatchValue(value=table)),
        FieldCondition(key="column", match=MatchAny(any=column_names)),
    ], raise_on_error=raise_on_error)


# ---------------------------------------------------------------------------
# Incremental update helpers (ddl_update / doc_update modes)
# ---------------------------------------------------------------------------

async def delete_records_by_canonical_key(
    company_code: str,
    connection_id: Any,
    canonical_keys: List[str],
) -> int:
    """Delete prior vector projections for governed canonical records."""
    if not canonical_keys:
        return 0
    from qdrant_client.models import FilterSelector, MatchAny

    collection = get_kb_collection_name(company_code, connection_id)
    conn = _require_connection_id(connection_id)
    try:
        client = await get_qdrant_client_async()
        if not await client.collection_exists(collection):
            return 0
        delete_filter = Filter(must=[
            FieldCondition(key="company_code", match=MatchValue(value=company_code)),
            FieldCondition(key="connection_id", match=MatchValue(value=conn)),
            FieldCondition(key="canonicalkey", match=MatchAny(any=canonical_keys)),
        ])
        count_result = await client.count(
            collection_name=collection,
            count_filter=delete_filter,
            exact=True,
        )
        await client.delete(
            collection_name=collection,
            points_selector=FilterSelector(filter=delete_filter),
        )
        return int(count_result.count if count_result else 0)
    except Exception:
        logger.exception(
            "delete_records_by_canonical_key failed for company=%s keys=%d",
            company_code,
            len(canonical_keys),
        )
        return 0

async def delete_kb_points_by_record_keys(
    company_code: str,
    connection_id: Any,
    record_keys: List[str],
) -> int:
    """Delete KB points for a set of governed record keys.

    Governed points (published via the vector outbox worker) store ``record_key``
    in the payload; legacy points (stored via ``store_kb_records``) store the same
    value under ``canonicalkey``.  A run's record keys match both, so the filter
    ORs the two fields — this covers every point a run may have created regardless
    of which write path produced it.

    Returns the count of matching points (best-effort; 0 on failure or missing collection).
    """
    if not record_keys:
        return 0
    from qdrant_client.models import FilterSelector, MatchAny

    collection = get_kb_collection_name(company_code, connection_id)
    conn = _require_connection_id(connection_id)
    try:
        client = await get_qdrant_client_async()
        if not await client.collection_exists(collection):
            return 0
        delete_filter = Filter(must=[
            FieldCondition(key="connection_id", match=MatchValue(value=conn)),
            Filter(should=[
                FieldCondition(key="record_key", match=MatchAny(any=record_keys)),
                FieldCondition(key="canonicalkey", match=MatchAny(any=record_keys)),
            ]),
        ])
        count_result = await client.count(
            collection_name=collection,
            count_filter=delete_filter,
            exact=True,
        )
        deleted_count = int(count_result.count if count_result else 0)
        await client.delete(
            collection_name=collection,
            points_selector=FilterSelector(filter=delete_filter),
        )
        logger.info(
            "delete_kb_points_by_record_keys: deleted %d point(s) for company=%s keys=%d",
            deleted_count, company_code, len(record_keys),
        )
        return deleted_count
    except Exception:
        logger.exception(
            "delete_kb_points_by_record_keys failed for company=%s keys=%d",
            company_code, len(record_keys),
        )
        return 0


async def delete_kb_points_by_ids(
    company_code: str,
    connection_id: Any,
    point_ids: List[str],
) -> int:
    """Delete KB points by explicit Qdrant point IDs (e.g. collected from doc_record_map).

    Best-effort; returns the number of requested point IDs (0 on failure or missing collection).
    """
    if not point_ids:
        return 0
    from qdrant_client.models import PointIdsList

    collection = get_kb_collection_name(company_code, connection_id)
    try:
        client = await get_qdrant_client_async()
        if not await client.collection_exists(collection):
            return 0
        await client.delete(
            collection_name=collection,
            points_selector=PointIdsList(points=point_ids),
        )
        logger.info(
            "delete_kb_points_by_ids: requested delete of %d point(s) for company=%s connection=%s",
            len(point_ids), company_code, connection_id,
        )
        return len(point_ids)
    except Exception:
        logger.exception(
            "delete_kb_points_by_ids failed for company=%s point_ids=%d",
            company_code, len(point_ids),
        )
        return 0


async def delete_kb_points_by_run_strict(
    company_code: str,
    connection_id: Any,
    run_id: str,
) -> int:
    """Delete and verify governed KB points carrying one exact run_id."""
    from qdrant_client.models import FilterSelector

    collection = get_kb_collection_name(company_code, connection_id)
    client = await get_qdrant_client_async()
    if not await client.collection_exists(collection):
        return 0
    delete_filter = Filter(must=[
        FieldCondition(key="company_code", match=MatchValue(value=company_code)),
        connection_id_match_filter(connection_id),
        FieldCondition(key="run_id", match=MatchValue(value=run_id)),
    ])
    before = await client.count(
        collection_name=collection,
        count_filter=delete_filter,
        exact=True,
    )
    await client.delete(
        collection_name=collection,
        points_selector=FilterSelector(filter=delete_filter),
        wait=True,
    )
    after = await client.count(
        collection_name=collection,
        count_filter=delete_filter,
        exact=True,
    )
    if after and after.count:
        raise RuntimeError(
            f"Qdrant KB purge verification failed: {after.count} point(s) remain"
        )
    return int(before.count if before else 0)


async def purge_connection_kb_collections_strict(
    company_code: str,
    connection_id: Any,
) -> Dict[str, int]:
    """Delete and verify both connection-scoped KB collections."""
    client = await get_qdrant_client_async()
    collections = {
        "knowledge_base": get_kb_collection_name(company_code, connection_id),
        "kb_values": get_kb_values_collection_name(company_code, connection_id),
    }
    deleted: Dict[str, int] = {}
    for store_name, collection_name in collections.items():
        if not await client.collection_exists(collection_name):
            deleted[store_name] = 0
            continue
        info = await client.get_collection(collection_name)
        deleted[store_name] = int(info.points_count or 0)
        await client.delete_collection(collection_name=collection_name)
        if await client.collection_exists(collection_name):
            raise RuntimeError(
                f"Qdrant purge verification failed for collection '{collection_name}'"
            )
    return deleted

async def delete_records_by_table_filter(
    company_code: str,
    connection_id: Any,
    table_names: List[str],
) -> int:
    """Delete ALL records where payload.tables contains any of table_names.

    Cascade-deletes every record type (table, column, join, constraint, metric,
    derived_logic, business_rule, role_mapping, flow, kpi) that references the
    deleted tables. One filter call handles all types.
    Returns the count of deleted points (best-effort; may be 0 on failure).
    """
    if not table_names:
        return 0
    from qdrant_client.models import Filter, FieldCondition, MatchAny, MatchValue, FilterSelector
    kb_log = logging.getLogger(f"kb_run.{company_code}")
    kb_log.info(
        "[DELETE_BY_TABLE] ENTER — company=%s  tables_to_delete=%s (%d)",
        company_code, table_names, len(table_names),
    )
    try:
        client = await get_qdrant_client_async()
        collection = get_kb_collection_name(company_code, connection_id)
        conn = _require_connection_id(connection_id)
        kb_log.info(
            "[DELETE_BY_TABLE] Counting records before delete — collection=%s  tables=%s",
            collection, table_names,
        )
        delete_filter = Filter(must=[
            FieldCondition(key="company_code", match=MatchValue(value=company_code)),
            FieldCondition(key="connection_id", match=MatchValue(value=conn)),
            FieldCondition(key="tables", match=MatchAny(any=table_names)),
        ])
        record_types = ["table", "column", "join", "constraint", "metric",
                        "derived_logic", "business_rule", "role_mapping", "flow", "kpi"]
        type_counts = {}
        for rtype in record_types:
            type_filter = Filter(must=[
                FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                FieldCondition(key="connection_id", match=MatchValue(value=conn)),
                FieldCondition(key="tables", match=MatchAny(any=table_names)),
                FieldCondition(key="type", match=MatchValue(value=rtype)),
            ])
            cr = await client.count(collection_name=collection, count_filter=type_filter, exact=True)
            if cr and cr.count:
                type_counts[rtype] = cr.count
        deleted_count = sum(type_counts.values())
        kb_log.info("[DELETE_BY_TABLE] PRE-DELETE BREAKDOWN — tables=%s  total=%d", table_names, deleted_count)
        for rtype, cnt in type_counts.items():
            kb_log.info("[DELETE_BY_TABLE]   %-20s = %d", rtype, cnt)
        if not type_counts:
            kb_log.info("[DELETE_BY_TABLE]   (no matching records found in Qdrant)")
        kb_log.info("[DELETE_BY_TABLE] Calling Qdrant delete now...")
        await client.delete(
            collection_name=collection,
            points_selector=FilterSelector(filter=delete_filter),
        )
        logger.info("delete_records_by_table_filter: deleted records for tables=%s count=%d", table_names, deleted_count)
        kb_log.info(
            "[DELETE_BY_TABLE] DONE — deleted_count=%d  tables=%s",
            deleted_count, table_names,
        )
        return deleted_count
    except Exception as exc:
        logger.error("delete_records_by_table_filter failed: %s", exc)
        kb_log.error("[DELETE_BY_TABLE] FAILED — %s  tables=%s", exc, table_names)
        return 0


def _build_column_pair_filter(
    company_code: str,
    connection_id: Any,
    column_ids: List[str],
) -> "Filter":
    """Build a Qdrant filter that matches non-table records belonging to any of the given
    table.column pairs.

    Records store columns as plain names (e.g. ``["CustomerID"]``) in the ``columns``
    payload field and table names in the ``tables`` field.  Searching for the combined
    string ``"Payments.CustomerID"`` therefore finds nothing.  Instead we build one
    sub-filter per pair — ``tables contains Table AND columns contains Column`` — and OR
    them together so that only records that actually belong to a deleted column are hit.

    ``type=table`` records are intentionally excluded: the table record for, say,
    ``Payments`` also carries ``columns: ["CustomerID", ...]`` (the full column list), so
    the compound filter would wrongly match and delete the entire table entry.  Table
    records must be patched in-place (``patch_table_record_columns``) rather than deleted.
    """
    from qdrant_client.models import Filter, FieldCondition, MatchAny, MatchValue
    pair_filters = []
    for col_id in column_ids:
        if "." in col_id:
            table_part, col_part = col_id.split(".", 1)
            # Records from different agents use inconsistent casing:
            # - agent2 (column records): original case e.g. "CustomerID"
            # - agent3 (join records): lowercase e.g. "customerid"
            # Search both variants so MatchAny hits regardless of which agent produced the record.
            table_variants = list({table_part, table_part.lower()})
            col_variants   = list({col_part,   col_part.lower()})
            pair_filters.append(Filter(must=[
                FieldCondition(key="tables",  match=MatchAny(any=table_variants)),
                FieldCondition(key="columns", match=MatchAny(any=col_variants)),
            ]))
        else:
            col_variants = list({col_id, col_id.lower()})
            pair_filters.append(Filter(must=[
                FieldCondition(key="columns", match=MatchAny(any=col_variants)),
            ]))
    return Filter(
        must=[
            FieldCondition(key="company_code", match=MatchValue(value=company_code)),
            connection_id_match_filter(connection_id),
            Filter(should=pair_filters),
        ],
        must_not=[
            FieldCondition(key="type", match=MatchValue(value="table")),
        ],
    )


async def delete_records_by_column_filter(
    company_code: str,
    connection_id: Any,
    column_ids: List[str],
) -> int:
    """Delete ALL records associated with any of the given deleted column pairs.

    column_ids must be in 'TableName.ColumnName' format (e.g. 'Payments.CustomerID').
    Qdrant records store columns as plain names in ``payload.columns`` and the parent
    table in ``payload.tables``, so a compound per-pair filter is required.
    Catches column, join, constraint, metric, derived_logic, role_mapping, and flow
    records bound to deleted columns.
    Returns the count of deleted points (best-effort; may be 0 on failure).
    """
    if not column_ids:
        return 0
    from qdrant_client.models import Filter, FieldCondition, MatchValue, FilterSelector
    kb_log = logging.getLogger(f"kb_run.{company_code}")
    kb_log.info(
        "[DELETE_BY_COLUMN] ENTER — company=%s  column_ids_to_delete=%s (%d)",
        company_code, column_ids, len(column_ids),
    )
    kb_log.info(
        "[DELETE_BY_COLUMN] NOTE: using compound table+column filter (records store columns as "
        "plain names, not 'Table.Column' strings; matching with ORIGINAL case)"
    )
    try:
        client = await get_qdrant_client_async()
        collection = get_kb_collection_name(company_code, connection_id)
        delete_filter = _build_column_pair_filter(company_code, connection_id, column_ids)
        kb_log.info(
            "[DELETE_BY_COLUMN] Counting records before delete — collection=%s  columns=%s",
            collection, column_ids,
        )
        record_types = ["table", "column", "join", "constraint", "metric",
                        "derived_logic", "business_rule", "role_mapping", "flow", "kpi"]
        type_counts = {}
        for rtype in record_types:
            type_filter = Filter(
                must=[
                    *delete_filter.must,
                    FieldCondition(key="type", match=MatchValue(value=rtype)),
                ],
                must_not=delete_filter.must_not,
            )
            cr = await client.count(collection_name=collection, count_filter=type_filter, exact=True)
            if cr and cr.count:
                type_counts[rtype] = cr.count
        deleted_count = sum(type_counts.values())
        kb_log.info("[DELETE_BY_COLUMN] PRE-DELETE BREAKDOWN — column_ids=%s  total=%d", column_ids, deleted_count)
        for rtype, cnt in type_counts.items():
            kb_log.info("[DELETE_BY_COLUMN]   %-20s = %d", rtype, cnt)
        if not type_counts:
            kb_log.info("[DELETE_BY_COLUMN]   (no matching records found in Qdrant)")
        kb_log.info("[DELETE_BY_COLUMN] Calling Qdrant delete now...")
        await client.delete(
            collection_name=collection,
            points_selector=FilterSelector(filter=delete_filter),
        )
        logger.info("delete_records_by_column_filter: deleted records for columns=%s count=%d", column_ids, deleted_count)
        kb_log.info(
            "[DELETE_BY_COLUMN] DONE — deleted_count=%d  column_ids=%s",
            deleted_count, column_ids,
        )
        return deleted_count
    except Exception as exc:
        logger.error("delete_records_by_column_filter failed: %s", exc)
        kb_log.error("[DELETE_BY_COLUMN] FAILED — %s  column_ids=%s", exc, column_ids)
        return 0


async def patch_table_record_columns(
    company_code: str,
    connection_id: Any,
    deleted_columns: Dict[str, List[str]],
    new_columns: Optional[Dict[str, List[str]]] = None,
) -> None:
    """Patch table records in Qdrant after a column addition or deletion.

    Because _stable_point_id for table records encodes the sorted column list,
    a column change requires a new point ID.  This function therefore does a
    delete-then-reinsert (reusing the existing dense + sparse vectors so no
    re-embedding is needed) rather than an in-place set_payload, ensuring:

      - the old record (stale column list, legacy point ID) is removed, and
      - the new record gets the correct column-aware point ID so that future
        pipeline upserts targeting the same column set hit the same point
        instead of silently overwriting a patched record.

    deleted_columns — {TableName: [col_name, ...]} columns that were dropped.
    new_columns     — {TableName: [col_name, ...]} columns that were added (optional).
    """
    from qdrant_client.models import (
        Filter, FieldCondition, MatchAny, MatchValue,
        FilterSelector, PointStruct,
    )
    kb_log = logging.getLogger(f"kb_run.{company_code}")
    new_columns = new_columns or {}

    affected_tables = set(deleted_columns.keys()) | set(new_columns.keys())
    if not affected_tables:
        return

    kb_log.info(
        "[PATCH_TABLE_COLS] ENTER — company=%s  affected_tables=%s  "
        "deleted_cols=%s  new_cols=%s",
        company_code, sorted(affected_tables),
        {t: deleted_columns.get(t, []) for t in affected_tables},
        {t: new_columns.get(t, []) for t in affected_tables},
    )

    try:
        client = await get_qdrant_client_async()
        collection = get_kb_collection_name(company_code, connection_id)
        conn = _require_connection_id(connection_id)

        table_filter = Filter(must=[
            FieldCondition(key="company_code", match=MatchValue(value=company_code)),
            FieldCondition(key="connection_id", match=MatchValue(value=conn)),
            FieldCondition(key="type", match=MatchValue(value="table")),
            FieldCondition(key="tables", match=MatchAny(any=list(affected_tables))),
        ])

        offset = None
        patched = 0
        while True:
            batch, offset = await client.scroll(
                collection_name=collection,
                scroll_filter=table_filter,
                with_payload=True,
                with_vectors=True,
                limit=100,
                offset=offset,
            )
            for pt in batch:
                payload = pt.payload or {}
                tables_list = payload.get("tables", [])
                if not tables_list:
                    continue
                table_name = tables_list[0]
                current_cols = list(payload.get("columns", []))

                del_set = set(deleted_columns.get(table_name, []))
                add_list = new_columns.get(table_name, [])

                updated_cols = [c for c in current_cols if c not in del_set]
                existing_set = set(updated_cols)
                for c in add_list:
                    if c not in existing_set:
                        updated_cols.append(c)

                if updated_cols == current_cols:
                    continue

                # Compute the new column-aware point ID.
                new_point_id = _stable_point_id(company_code, connection_id, {
                    "type": "table",
                    "metadata": {"columns": updated_cols},
                    "structureddata": {"tablename": table_name},
                })

                # Recompute inputhash to reflect the new column count so future
                # pipeline dedup checks stay accurate.
                sd = payload.get("structureddata", {})
                pk_cols = sd.get("primarykey", [])
                pk_str = ", ".join(pk_cols) if pk_cols else "none"
                table_type = sd.get("tabletype", "unknown")
                new_inputhash = hashlib.md5(
                    f"{table_name}:{table_type}:{len(updated_cols)}:{pk_str}".encode()
                ).hexdigest()

                updated_payload = {**payload, "columns": updated_cols, "inputhash": new_inputhash}

                # Delete old point by its inputhash (FilterSelector avoids point-ID
                # format mismatches between storage hex and scroll-returned UUID).
                old_inputhash = payload.get("inputhash", "")
                await client.delete(
                    collection_name=collection,
                    points_selector=FilterSelector(filter=Filter(must=[
                        FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                        FieldCondition(key="connection_id", match=MatchValue(value=conn)),
                        FieldCondition(key="inputhash",    match=MatchValue(value=old_inputhash)),
                        FieldCondition(key="type",         match=MatchValue(value="table")),
                    ])),
                )
                await client.upsert(
                    collection_name=collection,
                    points=[PointStruct(
                        id=new_point_id,
                        vector=pt.vector,
                        payload=updated_payload,
                    )],
                )
                kb_log.info(
                    "[PATCH_TABLE_COLS] patched table=%s  before=%s  after=%s  "
                    "old_point_id=%s  new_point_id=%s",
                    table_name, current_cols, updated_cols, pt.id, new_point_id,
                )
                patched += 1

            if offset is None:
                break

        kb_log.info("[PATCH_TABLE_COLS] DONE — patched %d table record(s)", patched)
    except Exception as exc:
        logger.error("patch_table_record_columns failed: %s", exc)
        kb_log.error("[PATCH_TABLE_COLS] FAILED — %s", exc)


async def fetch_all_inputhashes(company_code: str, connection_id: Any) -> set:
    """Paginated scroll that returns all inputhash values in the collection.

    Call AFTER any deletes, BEFORE inserting new records, so that replacement
    records are not incorrectly identified as duplicates of the just-deleted ones.
    """
    try:
        client = await get_qdrant_client_async()
        collection = get_kb_collection_name(company_code, connection_id)
        conn = _require_connection_id(connection_id)
        hashes: set = set()
        offset = None
        scroll_filter = Filter(must=[
            FieldCondition(key="company_code", match=MatchValue(value=company_code)),
            FieldCondition(key="connection_id", match=MatchValue(value=conn)),
        ])
        while True:
            batch, offset = await client.scroll(
                collection_name=collection,
                scroll_filter=scroll_filter,
                limit=2000,
                offset=offset,
                with_payload=["inputhash"],
                with_vectors=False,
            )
            for pt in batch:
                h = (pt.payload or {}).get("inputhash")
                if h:
                    hashes.add(h)
            if offset is None:
                break
        logger.debug(
            "fetch_all_inputhashes: found %d hashes for company=%s connection=%s",
            len(hashes), company_code, connection_id,
        )
        return hashes
    except Exception as exc:
        logger.error("fetch_all_inputhashes failed: %s", exc)
        return set()
