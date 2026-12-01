"""Self-improving clarification memory.

When the user answers a clarification, the (question, answer) pair is stored
per company. Later questions that overlap enough reuse the answer instead of
asking again. Matching is deterministic term overlap — no embedding call on
the hot path.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models import EngineMemory
from proactive_engine.config import get_engine_settings
from proactive_engine.tracing import log_stage

_TOKEN = re.compile(r"[a-z0-9][a-z0-9_\-]{1,}")
_STOP = frozenset(
    """
    the a an of to in on for and or by with from at is are was were be been this that these those
    what which who whom whose how many much show me give list tell please can could would should
    do does did i we our my your their it its as vs versus per each all any some than then there
    about into over under between during last this next top
    """.split()
)

_PENDING_TTL_S = 3600
_pending_fallback: dict[str, dict[str, Any]] = {}


def question_terms(text: str) -> set[str]:
    return {t for t in _TOKEN.findall((text or "").lower()) if t not in _STOP}


def _similarity(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


async def recall(
    db: AsyncSession,
    *,
    company_code: str,
    user_id: Optional[int],
    question: str,
    source_signature: str,
) -> list[dict[str, Any]]:
    """Return remembered clarifications relevant to ``question`` (best first)."""
    settings = get_engine_settings()
    terms = question_terms(question)
    if not terms or not company_code:
        return []
    rows = (
        await db.execute(
            select(EngineMemory)
            .where(EngineMemory.company_code == company_code)
            .order_by(EngineMemory.created_at.desc())
            .limit(settings.memory_max_entries)
        )
    ).scalars().all()
    scored = []
    for row in rows:
        if str(row.source_signature or "").startswith("branch:"):
            continue
        score = _similarity(terms, set((row.question_terms or "").split()))
        if row.source_signature and row.source_signature == source_signature:
            score += 0.1
        if row.user_id and user_id and row.user_id == user_id:
            score += 0.05
        if score >= settings.memory_match_threshold:
            scored.append((score, row))
    scored.sort(key=lambda item: item[0], reverse=True)
    top = scored[:3]
    if top:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        for _, row in top:
            row.hits = int(row.hits or 0) + 1
            row.last_used_at = now
        await db.commit()
    hits = [
        {
            "question": row.question_text,
            "clarification": row.clarification_question,
            "answer": row.answer_text,
            "score": round(score, 3),
        }
        for score, row in top
    ]
    log_stage("memory_recall", candidates=len(rows), hits=len(hits), best=hits[0]["score"] if hits else None)
    return hits


async def remember(
    db: AsyncSession,
    *,
    company_code: str,
    user_id: Optional[int],
    question: str,
    clarification_question: Optional[str],
    answer: str,
    source_signature: str,
) -> None:
    answer = (answer or "").strip()
    if not company_code or not answer or answer.lower() == "skip":
        return
    row = EngineMemory(
        company_code=company_code,
        user_id=user_id,
        source_signature=source_signature[:255],
        question_text=question[:4000],
        question_terms=" ".join(sorted(question_terms(question))),
        clarification_question=(clarification_question or "")[:4000] or None,
        answer_text=answer[:4000],
    )
    db.add(row)
    await db.commit()
    log_stage("memory_saved", question=question[:120], answer=answer[:120])


def _pending_key(session_id: int) -> str:
    return f"proactive_engine:pending:{session_id}"


async def set_pending_clarification(session_id: int, payload: dict[str, Any]) -> None:
    from services.cache import set_in_cache

    if not await set_in_cache(_pending_key(session_id), payload, ttl=_PENDING_TTL_S):
        _pending_fallback[_pending_key(session_id)] = payload


async def pop_pending_clarification(session_id: int) -> Optional[dict[str, Any]]:
    from services.cache import get_from_cache, redis_manager

    key = _pending_key(session_id)
    payload = await get_from_cache(key)
    if payload is not None and redis_manager.redis_client:
        try:
            await redis_manager.redis_client.delete(key)
        except Exception:  # noqa: BLE001
            pass
    if payload is None:
        payload = _pending_fallback.pop(key, None)
    return payload
