"""
Suggested Follow-up Questions — rule-engine path that mines existing question
banks (chat history, training examples, accepted feedback) so we don't have to
call the LLM for every follow-up suggestion.

Returns up to N suggestions. If fewer than N good candidates exist, returns
None so the caller can fall back to the existing LLM-based generator.

No new endpoints. No response shape changes. Drop-in replacement for the LLM
call inside `execute_agent_query_stream` (and any other call site).

Cache layer: Redis key `suggest:{company}:{conn}:{sha256(normalized_q)}` →
JSON list of suggested strings. Persistent value (no TTL); company-wide LRU
sorted set bounds memory the same way the playground cache does.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models import (
    AdminQueryTrainingExample,
    ChatMessage,
    ChatSession,
    Feedback,
)
from services.cache import get_from_cache, redis_manager

logger = logging.getLogger(__name__)

CACHE_KEY_PREFIX = "suggest"
LRU_MAX_ENTRIES = 1000
LRU_EVICT_BATCH = 50

# Tuning knobs
CANDIDATE_LIMIT_PER_SOURCE = 80
RECENT_DAYS_FOR_CHAT_HISTORY = 60
MIN_RELEVANCE_JACCARD = 0.10  # candidate must share at least this much with context
MAX_SAMENESS_JACCARD = 0.85   # candidate must NOT be ~identical to current question
MAX_DUPLICATE_JACCARD = 0.70  # among chosen, drop near-duplicates


# ─────────────────────────────────────────────────────────────────────────────
# Tokenisation + similarity
# ─────────────────────────────────────────────────────────────────────────────

_STOPWORDS = {
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
    "of", "in", "on", "for", "to", "and", "or", "but", "with", "by", "at",
    "from", "as", "this", "that", "these", "those", "it", "its",
    "i", "we", "you", "they", "he", "she",
    "what", "which", "who", "whom", "where", "when", "why", "how",
    "show", "give", "list", "find", "get", "see", "tell",
    "many", "much", "some", "any", "all", "each", "every",
    "do", "does", "did", "have", "has", "had", "can", "could", "would", "should",
    "me", "my", "us", "our", "your",
}

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_PUNCT_RE = re.compile(r"[^\w\s]")
_WS_RE = re.compile(r"\s+")


def _tokenize(text: str) -> set:
    """Lowercase + strip stopwords + return set of meaningful tokens."""
    if not text:
        return set()
    return {
        t for t in _TOKEN_RE.findall(text.lower())
        if t not in _STOPWORDS and len(t) > 1
    }


def _jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _normalize_question(q: str) -> str:
    q = (q or "").lower().strip()
    q = _PUNCT_RE.sub(" ", q)
    return _WS_RE.sub(" ", q).strip()


# ─────────────────────────────────────────────────────────────────────────────
# Redis cache (persistent value + company-wide LRU bound)
# ─────────────────────────────────────────────────────────────────────────────

def _cache_key(company_code: str, connection_id: int, question: str) -> str:
    digest = hashlib.sha256(_normalize_question(question).encode("utf-8")).hexdigest()
    return f"{CACHE_KEY_PREFIX}:{company_code}:{connection_id}:{digest}"


def _lru_set_key(company_code: str) -> str:
    return f"{CACHE_KEY_PREFIX}:lru:{company_code}"


async def _record_lru_and_evict(company_code: str, key: str) -> None:
    client = redis_manager.redis_client
    if not client:
        return
    try:
        lru_key = _lru_set_key(company_code)
        await client.zadd(lru_key, {key: time.time()})
        size = await client.zcard(lru_key)
        if size > LRU_MAX_ENTRIES:
            evict = min(size - LRU_MAX_ENTRIES, LRU_EVICT_BATCH)
            oldest = await client.zrange(lru_key, 0, evict - 1)
            if oldest:
                ks = [k.decode() if isinstance(k, bytes) else k for k in oldest]
                await client.delete(*ks)
                await client.zrem(lru_key, *ks)
                logger.info(
                    "[suggest:evict] count=%d company=%s (cap=%d)",
                    len(ks), company_code, LRU_MAX_ENTRIES,
                )
    except Exception as exc:
        logger.warning("[suggest:lru:fail] company=%s err=%s", company_code, exc)


async def _touch_lru(company_code: str, key: str) -> None:
    client = redis_manager.redis_client
    if not client:
        return
    try:
        await client.zadd(_lru_set_key(company_code), {key: time.time()})
    except Exception:
        pass


async def _redis_set_persistent(key: str, value: list) -> bool:
    client = redis_manager.redis_client
    if not client:
        return False
    try:
        await client.set(key, json.dumps(value, default=str))
        return True
    except Exception as exc:
        logger.warning("[suggest] redis SET failed: %s", exc)
        return False


# ─────────────────────────────────────────────────────────────────────────────
# Candidate gathering — pulls from existing tables, no new infra
# ─────────────────────────────────────────────────────────────────────────────

async def _gather_candidates(
    db: AsyncSession,
    company_code: str,
    connection_id: int,
) -> List[dict]:
    """Pull candidate questions from chat history, training examples, feedback."""
    out: List[dict] = []

    # 1. Frequent recent questions from real chat sessions (excludes playground)
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(days=RECENT_DAYS_FOR_CHAT_HISTORY)
        stmt = (
            select(
                ChatMessage.content,
                func.count(ChatMessage.id).label("freq"),
            )
            .join(ChatSession, ChatSession.id == ChatMessage.session_id)
            .where(
                ChatMessage.message_type == "user",
                ChatMessage.connection_id == connection_id,
                ChatMessage.created_at >= cutoff,
                func.coalesce(ChatSession.is_playground, 0) == 0,
            )
            .group_by(ChatMessage.content)
            .order_by(desc("freq"))
            .limit(CANDIDATE_LIMIT_PER_SOURCE)
        )
        r = await db.execute(stmt)
        for row in r.all():
            q = (row.content or "").strip()
            if q:
                out.append({"q": q, "source": "chat", "weight": float(row.freq) + 1.0})
    except Exception as exc:
        logger.warning("[suggest] chat history source failed: %s", exc)

    # 2. Active admin training examples (highest-quality signal)
    try:
        stmt = (
            select(AdminQueryTrainingExample.question)
            .where(
                AdminQueryTrainingExample.company_id == company_code,
                AdminQueryTrainingExample.connection_id == connection_id,
                AdminQueryTrainingExample.is_active == 1,
            )
            .limit(CANDIDATE_LIMIT_PER_SOURCE)
        )
        r = await db.execute(stmt)
        for (q,) in r.all():
            q = (q or "").strip()
            if q:
                out.append({"q": q, "source": "training", "weight": 5.0})
    except Exception as exc:
        logger.warning("[suggest] training example source failed: %s", exc)

    # 3. Satisfied feedback (admin-vetted correct answers)
    try:
        stmt = (
            select(Feedback.original_query)
            .where(
                Feedback.company_id == company_code,
                Feedback.connection_id == connection_id,
                Feedback.feedback_type == "satisfied",
                Feedback.is_active == 1,
            )
            .limit(CANDIDATE_LIMIT_PER_SOURCE)
        )
        r = await db.execute(stmt)
        for (q,) in r.all():
            q = (q or "").strip()
            if q:
                out.append({"q": q, "source": "feedback", "weight": 3.0})
    except Exception as exc:
        logger.warning("[suggest] feedback source failed: %s", exc)

    return out


# ─────────────────────────────────────────────────────────────────────────────
# Scoring + selection
# ─────────────────────────────────────────────────────────────────────────────

def _build_context_tokens(
    last_question: str,
    chart_title: Optional[str],
    columns: Optional[List[str]],
) -> set:
    """Combine last question, chart title and column names into one token set."""
    ctx = _tokenize(last_question)
    ctx |= _tokenize(chart_title or "")
    for c in (columns or [])[:8]:
        ctx |= _tokenize((c or "").replace("_", " "))
    return ctx


def _select_top_n(
    candidates: List[dict],
    last_question: str,
    chart_title: Optional[str],
    columns: Optional[List[str]],
    n: int,
) -> List[str]:
    """Score, dedupe, diversify and return up to N suggestions."""
    # De-dup repeated entries from different sources — combine weights
    merged: dict = {}
    for c in candidates:
        norm = _normalize_question(c["q"])
        if not norm:
            continue
        if norm in merged:
            merged[norm]["weight"] += c["weight"] * 0.3  # bump duplicates
        else:
            merged[norm] = dict(c)

    last_tokens = _tokenize(last_question)
    context_tokens = _build_context_tokens(last_question, chart_title, columns)

    scored: List[tuple] = []  # (score, question, tokens)
    for entry in merged.values():
        q = entry["q"]
        q_tokens = _tokenize(q)
        if not q_tokens:
            continue
        relevance = _jaccard(q_tokens, context_tokens)
        if relevance < MIN_RELEVANCE_JACCARD:
            continue
        sameness = _jaccard(q_tokens, last_tokens)
        if sameness >= MAX_SAMENESS_JACCARD:
            continue  # too close to original — would suggest the same question
        score = (relevance + 0.3) * entry["weight"]
        scored.append((score, q, q_tokens))

    scored.sort(key=lambda x: -x[0])

    # Diversify: drop candidates too similar to ones already chosen
    chosen: List[str] = []
    chosen_tokens: List[set] = []
    for _, q, q_tokens in scored:
        if any(_jaccard(q_tokens, ct) >= MAX_DUPLICATE_JACCARD for ct in chosen_tokens):
            continue
        chosen.append(q)
        chosen_tokens.append(q_tokens)
        if len(chosen) >= n:
            break

    return chosen


# ─────────────────────────────────────────────────────────────────────────────
# Public entry point
# ─────────────────────────────────────────────────────────────────────────────

async def suggest_followups(
    db: AsyncSession,
    company_code: str,
    connection_id: int,
    last_question: str,
    chart_title: Optional[str] = None,
    columns: Optional[List[str]] = None,
    n: int = 2,
) -> Optional[List[str]]:
    """
    Return up to N follow-up question strings sourced from existing question
    banks. Returns None if fewer than N good candidates were found — the
    caller should then fall back to its existing LLM-based generator.
    """
    if not company_code or not connection_id or not last_question:
        logger.info(
            "[suggest:skip] reason=missing-args company=%s conn=%s",
            company_code, connection_id,
        )
        return None

    # Cache lookup
    key = _cache_key(company_code, connection_id, last_question)
    cached = await get_from_cache(key)
    if isinstance(cached, list) and len(cached) >= n:
        await _touch_lru(company_code, key)
        logger.info(
            "[suggest:hit:cache] company=%s conn=%s count=%d key=…%s",
            company_code, connection_id, len(cached[:n]), key[-12:],
        )
        return cached[:n]

    candidates = await _gather_candidates(db, company_code, connection_id)
    if not candidates:
        logger.info(
            "[suggest:miss] reason=no-candidates company=%s conn=%s",
            company_code, connection_id,
        )
        return None

    chosen = _select_top_n(candidates, last_question, chart_title, columns, n)
    if len(chosen) < n:
        logger.info(
            "[suggest:miss] reason=insufficient-matches company=%s conn=%s "
            "candidates=%d chosen=%d need=%d",
            company_code, connection_id, len(candidates), len(chosen), n,
        )
        return None

    # Persist + LRU-bound the cache
    if await _redis_set_persistent(key, chosen):
        await _record_lru_and_evict(company_code, key)
    logger.info(
        "[suggest:hit:rule-engine] company=%s conn=%s count=%d candidates=%d",
        company_code, connection_id, len(chosen), len(candidates),
    )
    return chosen
