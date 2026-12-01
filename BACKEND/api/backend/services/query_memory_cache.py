"""
Query Memory Cache
-------------------
Serves chat queries from a Redis-backed cache when the same question has been
"added to memory" by an admin in the playground.

Two-tier lookup:
  L1 — Redis exact-match by SHA256(normalized question)
  L2 — Qdrant semantic search on `sql_context_knowledge_base` (training examples)
       at a high score threshold (default 0.98) to catch close paraphrases.

A cache hit emits the same SSE shape as the regular pipeline so the frontend
needs no changes.

Eviction: per-(company, connection) LRU, capped at LRU_MAX_ENTRIES. No TTL
on the actual cached values — hot questions stay forever, cold ones get
evicted only when the cap is exceeded.

Permission gate: serves the cached payload only if the requesting user has
read access to the connection (any company member with role-grant or
dashboard-derived access — same logic as `calculate_connection_permission`).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from typing import AsyncGenerator, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models import AdminQueryTrainingExample, Connection, User
from nlsql.agent_core.memory import persist_assistant_turn
from schemas import AgentStep
from core.maven_db_guard import (
    MAVEN_DB_OFF_HOURS_ERROR_CODE,
    MavenDBAccessRestrictedError,
    format_maven_db_restricted_sse_event,
    is_maven_db_access_allowed,
    is_maven_db_connection,
)
from services.cache import get_from_cache, invalidate_cache_pattern, redis_manager
from services.vector_db import search_training_examples
from utils.permissions import calculate_connection_permission

logger = logging.getLogger(__name__)

CACHE_KEY_PREFIX = "qcache"
SEMANTIC_SCORE_THRESHOLD = 0.98

# LRU eviction (per company+connection)
LRU_MAX_ENTRIES = 1000   # max cached questions per scope
LRU_EVICT_BATCH = 50     # how many to drop when over the cap


# ─────────────────────────────────────────────────────────────────────────────
# Normalisation + key
# ─────────────────────────────────────────────────────────────────────────────

_PUNCT_RE = re.compile(r"[^\w\s]")
_WS_RE = re.compile(r"\s+")


def _normalize_question(q: str) -> str:
    """Lowercase, strip punctuation, collapse whitespace."""
    q = (q or "").lower().strip()
    q = _PUNCT_RE.sub(" ", q)
    q = _WS_RE.sub(" ", q).strip()
    return q


def _cache_key(company_code: str, connection_id: int, question: str) -> str:
    norm = _normalize_question(question)
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()
    return f"{CACHE_KEY_PREFIX}:{company_code}:{connection_id}:{digest}"


def _lru_set_key(company_code: str) -> str:
    """Company-wide LRU index — all connections share one eviction pool."""
    return f"{CACHE_KEY_PREFIX}:lru:{company_code}"


# ─────────────────────────────────────────────────────────────────────────────
# Redis primitives (persistent SET + LRU bookkeeping)
# ─────────────────────────────────────────────────────────────────────────────

async def _redis_set_persistent(key: str, value: dict) -> bool:
    """Write a JSON value to Redis with no expiry — LRU controls lifetime."""
    client = redis_manager.redis_client
    if not client:
        return False
    try:
        await client.set(key, json.dumps(value, default=str))
        return True
    except Exception as exc:
        logger.warning("[qcache] redis SET failed: %s", exc)
        return False


async def _lru_record_and_evict(company_code: str, cache_key: str) -> None:
    """Record an access in the company-wide LRU set; evict oldest if over cap."""
    client = redis_manager.redis_client
    if not client:
        return
    try:
        lru_key = _lru_set_key(company_code)
        await client.zadd(lru_key, {cache_key: time.time()})

        size = await client.zcard(lru_key)
        if size > LRU_MAX_ENTRIES:
            evict_count = min(size - LRU_MAX_ENTRIES, LRU_EVICT_BATCH)
            oldest = await client.zrange(lru_key, 0, evict_count - 1)
            if oldest:
                oldest_keys = [k.decode() if isinstance(k, bytes) else k for k in oldest]
                await client.delete(*oldest_keys)
                await client.zrem(lru_key, *oldest_keys)
                logger.info(
                    "[qcache:evict] count=%d company=%s (cap=%d)",
                    len(oldest_keys), company_code, LRU_MAX_ENTRIES,
                )
    except Exception as exc:
        logger.warning("[qcache] LRU bookkeeping failed: %s", exc)


async def _lru_touch(company_code: str, cache_key: str) -> None:
    """Bump an entry's LRU score on read — keeps hot questions alive."""
    client = redis_manager.redis_client
    if not client:
        return
    try:
        await client.zadd(_lru_set_key(company_code), {cache_key: time.time()})
    except Exception as exc:
        logger.debug("[qcache] LRU touch failed: %s", exc)


# ─────────────────────────────────────────────────────────────────────────────
# Cache write / invalidate (called from playground create / update / delete)
# ─────────────────────────────────────────────────────────────────────────────

async def store_training_example_in_cache(
    *,
    company_code: str,
    connection_id: int,
    question: str,
    response_payload: dict,
) -> None:
    """Write a freshly-saved training example into Redis (no TTL, LRU-bounded)."""
    if not company_code or not connection_id or not question or not response_payload:
        logger.info("[qcache:store:skip] reason=missing-args company=%s conn=%s",
                    company_code, connection_id)
        return
    key = _cache_key(company_code, connection_id, question)
    if await _redis_set_persistent(key, response_payload):
        await _lru_record_and_evict(company_code, key)
        logger.info(
            "[qcache:store] company=%s conn=%s key=…%s q=%r",
            company_code, connection_id, key[-12:], question[:80],
        )
    else:
        logger.warning(
            "[qcache:store:fail] redis-write-failed company=%s conn=%s",
            company_code, connection_id,
        )


async def invalidate_for_connection(company_code: str, connection_id: int) -> int:
    """Drop all cached answers for (company, connection) and ZREM them from
    the company-wide LRU set — without nuking other connections' entries."""
    pattern = f"{CACHE_KEY_PREFIX}:{company_code}:{connection_id}:*"
    client = redis_manager.redis_client
    if not client:
        logger.info("[qcache:invalidate:skip] reason=redis-unavailable company=%s conn=%s",
                    company_code, connection_id)
        return await invalidate_cache_pattern(pattern)

    try:
        keys: list[bytes | str] = []
        async for k in client.scan_iter(match=pattern):
            keys.append(k)
        if not keys:
            logger.info("[qcache:invalidate] count=0 company=%s conn=%s (nothing to drop)",
                        company_code, connection_id)
            return 0
        await client.delete(*keys)
        decoded = [k.decode() if isinstance(k, bytes) else k for k in keys]
        await client.zrem(_lru_set_key(company_code), *decoded)
        logger.info(
            "[qcache:invalidate] count=%d company=%s conn=%s",
            len(keys), company_code, connection_id,
        )
        return len(keys)
    except Exception as exc:
        logger.warning("[qcache:invalidate:fail] company=%s conn=%s err=%s",
                       company_code, connection_id, exc)
        return 0


# ─────────────────────────────────────────────────────────────────────────────
# Lookup
# ─────────────────────────────────────────────────────────────────────────────

async def _find_payload(
    db: AsyncSession,
    company_code: str,
    connection_id: int,
    question: str,
) -> Optional[dict]:
    """Return the cached/training response payload, or None."""

    # L1: Redis exact-match
    key = _cache_key(company_code, connection_id, question)
    cached = await get_from_cache(key)
    if cached:
        await _lru_touch(company_code, key)  # keep hot entries alive
        logger.info(
            "[qcache:hit:L1] company=%s conn=%s key=…%s q=%r",
            company_code, connection_id, key[-12:], question[:80],
        )
        return cached

    # L2: Qdrant semantic search
    try:
        results = search_training_examples(
            query=question,
            company_id=company_code,
            connection_id=connection_id,
            top_k=1,
            score_threshold=SEMANTIC_SCORE_THRESHOLD,
        )
    except Exception as exc:
        logger.warning(
            "[qcache:miss] reason=semantic-search-error company=%s conn=%s err=%s",
            company_code, connection_id, exc,
        )
        return None

    if not results:
        logger.info(
            "[qcache:miss] reason=no-semantic-match company=%s conn=%s threshold=%.2f q=%r",
            company_code, connection_id, SEMANTIC_SCORE_THRESHOLD, question[:80],
        )
        return None

    example_id = results[0].get("example_id")
    if not example_id:
        logger.info(
            "[qcache:miss] reason=match-without-example-id company=%s conn=%s",
            company_code, connection_id,
        )
        return None

    # Load full payload from MySQL
    row = (
        await db.execute(
            select(AdminQueryTrainingExample).where(
                AdminQueryTrainingExample.id == int(example_id),
                AdminQueryTrainingExample.is_active == 1,
            )
        )
    ).scalar_one_or_none()
    if not row or not row.response_payload:
        logger.info(
            "[qcache:miss] reason=example-row-missing-or-inactive example_id=%s",
            example_id,
        )
        return None

    try:
        payload = json.loads(row.response_payload)
    except (json.JSONDecodeError, TypeError):
        logger.warning(
            "[qcache:miss] reason=payload-parse-failed example_id=%s",
            example_id,
        )
        return None

    # Backfill L1 (no TTL — LRU controls lifetime)
    if await _redis_set_persistent(key, payload):
        await _lru_record_and_evict(company_code, key)
    logger.info(
        "[qcache:hit:L2] company=%s conn=%s example_id=%s score=%.3f q=%r",
        company_code, connection_id, example_id, results[0].get("score", 0), question[:80],
    )
    return payload


# ─────────────────────────────────────────────────────────────────────────────
# SSE stream for a cache hit
# ─────────────────────────────────────────────────────────────────────────────

async def _execute_cached_sql(connection, sql_query: str) -> tuple[list, list]:
    """Re-run a cached SQL string against the live connection pool.
    Returns (rows_as_dicts, column_names). Raises on failure."""
    import asyncio as _asyncio
    from sqlalchemy import text
    from core.connection_pool import connection_pool
    from services.agent_connection_utils import ensure_connection_pool_and_langchain_db
    from utils.report_helpers import convert_decimals_for_json, format_dates_in_data

    await ensure_connection_pool_and_langchain_db(connection)

    pool_info = connection_pool.pools.get(connection.id)
    if not pool_info:
        raise RuntimeError("Connection pool unavailable")
    db_engine = pool_info["pool"]

    def _run_sync():
        from utils.query_timeout import apply_statement_timeout, estimate_query_timeout_seconds
        timeout_s = estimate_query_timeout_seconds(sql_query)
        with db_engine.connect() as conn:
            apply_statement_timeout(conn, timeout_s)
            result = conn.execute(text(sql_query))
            cols = list(result.keys())
            return [dict(zip(cols, row)) for row in result.fetchall()], cols

    rows, cols = await _asyncio.to_thread(_run_sync)
    rows = format_dates_in_data(convert_decimals_for_json(rows))
    return rows, cols


def _synthesize_content(rows: list, cols: list) -> str:
    """When the cached payload had no `content` text, build something readable
    so the FE has a non-empty assistant message to render."""
    if not rows:
        return "No matching records were found."
    if len(rows) == 1 and len(cols) == 1:
        col = cols[0] if isinstance(cols[0], str) else next(iter(rows[0].keys()))
        val = rows[0].get(col)
        pretty = col.replace("_", " ").title()
        return f"{pretty}: {val}"
    return f"Found {len(rows)} record{'s' if len(rows) != 1 else ''}."


def _sse(d: dict) -> str:
    return f"data: {json.dumps(d, default=str)}\n\n"


def _chunk_text(text: str, chunk_chars: int = 6) -> List[str]:
    """Split a string into small chunks so token-stream events feel like an
    LLM typing the answer out, without slowing things down."""
    if not text:
        return []
    return [text[i:i + chunk_chars] for i in range(0, len(text), chunk_chars)]


async def _stream_cached_payload(
    payload: dict,
    db_session_id: int,
    db: AsyncSession,
    connection: Connection,
) -> AsyncGenerator[str, None]:
    """Re-execute the cached SQL on the live DB and stream the result as SSE.

    The cache holds the SQL + chart configuration (plot type, axes, title).
    The data itself is fetched fresh on every hit so the answer is current.
    """
    sql_query = (payload.get("sql_query") or "").strip()
    response_type = payload.get("response_type") or "answer"

    # 1) Mimic the normal pipeline's lifecycle so the FE renders this cache
    #    hit with the same accordion / token-streaming behaviour as a regular
    #    answer. Phases (analysis → investigation → execution → synthesis)
    #    and icon / status fields match what nlsql.agent_core.streaming emits.
    yield _sse({
        "type": "thinking",
        "node": "intent_analyzer",
        "step": "intent",
        "message": "Analyzing your question...",
        "title": "Analyzing your question",
        "phase": "analysis",
        "icon": "brain",
        "status": "running",
    })
    yield _sse({
        "type": "thinking",
        "node": "table_grounder",
        "step": "grounding",
        "message": "Identifying the right tables...",
        "title": "Identifying the right tables",
        "phase": "analysis",
        "icon": "search",
        "status": "running",
    })
    yield _sse({
        "type": "thinking",
        "node": "planner",
        "step": "planning",
        "message": "Building the query plan...",
        "title": "Building the query plan",
        "phase": "analysis",
        "icon": "clipboard-list",
        "status": "running",
    })
    yield _sse({
        "type": "step_start",
        "step_id": 1,
        "tool_name": "execute_sql",
        "description": "Executing query against the database",
        "plan_step_label": "Run query",
        "title": "Running query",
        "phase": "investigation",
        "icon": "database",
        "status": "running",
    })

    # 2) Re-run the SQL on the live connection. If anything fails (or there's
    #    no SQL at all, e.g. a pure-text answer), fall back to the cached data.
    fresh_rows: list = payload.get("data") or []
    fresh_cols: list = payload.get("columns") or []
    used_fresh = False
    if sql_query:
        try:
            fresh_rows, fresh_cols = await _execute_cached_sql(connection, sql_query)
            used_fresh = True
            logger.info(
                "[qcache:exec] sql executed conn=%s rows=%d sql=%s",
                connection.id, len(fresh_rows), sql_query[:120],
            )
        except MavenDBAccessRestrictedError:
            logger.info(
                "[qcache:exec:restricted] conn=%s error_code=%s",
                connection.id,
                MAVEN_DB_OFF_HOURS_ERROR_CODE,
            )
            yield format_maven_db_restricted_sse_event()
            return
        except Exception as exc:
            logger.warning(
                "[qcache:exec:fail] conn=%s err=%s sql=%s",
                connection.id, exc, sql_query[:120],
            )

    # 3) Tell the FE the executor step is done — same shape the normal
    #    pipeline uses for the step accordion to flip to "done"
    yield _sse({
        "type": "step_complete",
        "step_id": 1,
        "tool_name": "execute_sql",
        "result_summary": f"Query returned {len(fresh_rows)} row{'s' if len(fresh_rows) != 1 else ''}.",
        "title": f"Query returned {len(fresh_rows)} row{'s' if len(fresh_rows) != 1 else ''}",
        "status": "done",
    })

    yield _sse({
        "type": "thinking",
        "node": "synthesizer",
        "step": "synthesis",
        "message": "Composing the answer...",
        "title": "Composing the answer",
        "phase": "synthesis",
        "icon": "sparkles",
        "status": "running",
    })

    # 4) Synthesise content text if the cached payload didn't have one
    content = (payload.get("content") or "").strip()
    if not content:
        content = _synthesize_content(fresh_rows, fresh_cols)

    # 5) Stream the answer text as token chunks the way the LLM would —
    #    this is what gives the FE its typewriter effect on chat bubbles.
    yield _sse({"type": "reasoning_start", "node": "synthesizer", "step": "synthesis"})
    for chunk in _chunk_text(content):
        yield _sse({"type": "token", "content": chunk})
    yield _sse({"type": "reasoning_complete", "node": "synthesizer", "step": "synthesis"})

    # 6) Build the final payload — cached chart config + fresh data
    final_payload = {
        **payload,
        "data": fresh_rows,
        "data_row_count": len(fresh_rows),
        "columns": fresh_cols,
        "content": content,
        "session_id": db_session_id,
        "response_type": response_type,
        "sql_query": sql_query or payload.get("sql_query"),
    }

    final_event = AgentStep(
        step=2,
        message="Complete",
        is_final=True,
        step_type="final_answer",
        phase="synthesis",
        status="done",
        response_type=response_type,
        content=content,
        payload=final_payload,
    ).model_dump_json()
    yield f"data: {final_event}\n\n"

    # 7) Standard terminator the FE listens for
    yield _sse({"type": "complete"})

    # 6) Persist into chat_messages so history is consistent
    chart_data_str = None
    if response_type == "chart" and fresh_rows:
        try:
            chart_data_str = json.dumps({
                "plot_type": payload.get("plot_type"),
                "title": payload.get("title"),
                "x_axis": payload.get("x_axis"),
                "y_axis": payload.get("y_axis"),
                "data": fresh_rows,
            }, default=str)
        except Exception:
            chart_data_str = None
    await persist_assistant_turn(
        db_session_id, content, sql_query=sql_query, chart_data=chart_data_str, db=db
    )

    logger.info(
        "[qcache:served] conn=%s session=%s used_fresh_sql=%s rows=%d",
        connection.id, db_session_id, used_fresh, len(fresh_rows),
    )


# ─────────────────────────────────────────────────────────────────────────────
# Public entry point
# ─────────────────────────────────────────────────────────────────────────────

async def try_serve_from_memory(
    *,
    db: AsyncSession,
    user: User,
    connection: Connection,
    query: str,
    db_session_id: int,
) -> Optional[AsyncGenerator[str, None]]:
    """
    If a curated training example matches this query and the user has access
    to the connection, return an SSE generator that streams the cached answer.
    Otherwise return None and let the normal pipeline run.
    """
    # Unconditional entry breadcrumb — proves the function was reached for
    # every chat request, regardless of company/perm/payload outcome.
    logger.info(
        "[qcache:enter] user=%s conn=%s company=%s q=%r",
        getattr(user, "id", None),
        getattr(connection, "id", None),
        getattr(user, "company_id", None),
        (query or "")[:80],
    )
    company_code = user.company_id
    if not company_code or not query or not query.strip():
        logger.info(
            "[qcache:skip] reason=missing-company-or-query user=%s conn=%s",
            user.id, getattr(connection, "id", None),
        )
        return None

    # Permission gate — must come BEFORE we look up cached data so we don't
    # leak existence by timing.
    try:
        perm = await calculate_connection_permission(user, connection, db)
    except Exception as exc:
        logger.warning(
            "[qcache:skip] reason=permission-check-error user=%s conn=%s err=%s",
            user.id, connection.id, exc,
        )
        return None
    if perm is None:
        logger.info(
            "[qcache:skip] reason=no-connection-permission user=%s conn=%s company=%s",
            user.id, connection.id, company_code,
        )
        return None

    if is_maven_db_connection(connection) and not is_maven_db_access_allowed():
        logger.info(
            "[qcache:skip] reason=maven-off-hours user=%s conn=%s error_code=%s",
            user.id,
            connection.id,
            MAVEN_DB_OFF_HOURS_ERROR_CODE,
        )
        return None

    payload = await _find_payload(db, company_code, connection.id, query)
    if payload is None:
        # _find_payload already emitted the specific miss reason
        return None

    logger.info(
        "[qcache:serve] company=%s conn=%s user=%s",
        company_code, connection.id, user.id,
    )
    return _stream_cached_payload(payload, db_session_id, db, connection)
