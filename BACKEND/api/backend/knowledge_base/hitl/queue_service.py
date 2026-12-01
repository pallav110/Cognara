"""
HITL Queue Service — Scoped CRUD over kb_hitl_queue.

All functions take an open AsyncSession and do NOT call commit().
Transaction ownership belongs to the route handler or worker job boundary.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models import KBHitlQueue
from knowledge_base.governance.utils import utcnow

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# INSERT
# ---------------------------------------------------------------------------

async def add_question(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    gate: str,
    question_id: str,
    payload_json: str,
    round: int = 1,
    question_type: Optional[str] = None,
    domain: Optional[str] = None,
    subject_key: Optional[str] = None,
    claim_id: Optional[str] = None,
    linked_kind: Optional[str] = None,
    linked_id: Optional[int] = None,
    blocking: int = 1,
    supersedes_question_id: Optional[str] = None,
) -> KBHitlQueue:
    """
    Insert a single HITL question. Does NOT call db.commit().
    Skipped silently if duplicate (run_id, gate, question_id).
    """
    stmt = (
        insert(KBHitlQueue.__table__)
        .prefix_with("IGNORE")
        .values(
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            gate=gate,
            round=round,
            question_type=question_type,
            domain=domain,
            subject_key=subject_key,
            claim_id=claim_id,
            linked_kind=linked_kind,
            linked_id=linked_id,
            blocking=blocking,
            question_id=question_id,
            payload_json=payload_json,
            supersedes_question_id=supersedes_question_id,
            status="pending",
            created_at=utcnow(),
        )
    )
    await db.execute(stmt)

    return await get_question(
        db,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        question_id=question_id,
    )


async def bulk_add_questions(
    db: AsyncSession,
    questions: List[Dict[str, Any]],
) -> int:
    """
    Batch-insert questions, skipping duplicates via INSERT IGNORE.
    Does NOT call db.commit().
    """
    if not questions:
        return 0

    bind = getattr(db, "bind", None)
    if bind is None and hasattr(db, "sync"):
        bind = getattr(db.sync, "bind", None)
    dialect_name = getattr(bind, "dialect", None)
    dialect_name = getattr(dialect_name, "name", "mysql") if dialect_name else "mysql"
    prefix = "OR IGNORE" if dialect_name == "sqlite" else "IGNORE"

    stmt = insert(KBHitlQueue.__table__).prefix_with(prefix)
    res = await db.execute(stmt, questions)

    inserted_count = 0
    if res is not None and hasattr(res, "rowcount"):
        rowcount = res.rowcount
        if isinstance(rowcount, int) and rowcount >= 0:
            inserted_count = rowcount
        elif hasattr(rowcount, "__int__"):
            try:
                inserted_count = int(rowcount)
            except Exception:
                inserted_count = len(questions)
        else:
            inserted_count = len(questions)
    else:
        inserted_count = len(questions)

    logger.info(
        "bulk_add_questions: %d attempted, %d inserted (INSERT IGNORE — duplicates skipped silently)",
        len(questions),
        inserted_count,
    )
    return inserted_count


# ---------------------------------------------------------------------------
# SELECT & LOCK
# ---------------------------------------------------------------------------

async def get_pending_questions(
    db: AsyncSession,
    company_code: str,
    connection_id: int,
    run_id: str,
    gate: Optional[str] = None,
    round: Optional[int] = None,
) -> List[KBHitlQueue]:
    """Return all pending (unanswered) questions for a run, newest first."""
    stmt = (
        select(KBHitlQueue)
        .where(
            KBHitlQueue.company_code == company_code,
            KBHitlQueue.connection_id == connection_id,
            KBHitlQueue.run_id == run_id,
            KBHitlQueue.status == "pending",
        )
        .order_by(KBHitlQueue.created_at.desc())
    )
    if gate is not None:
        stmt = stmt.where(KBHitlQueue.gate == gate)
    if round is not None:
        stmt = stmt.where(KBHitlQueue.round == round)

    result = await db.execute(stmt)
    return list(result.scalars().all())


async def lock_pending_batch(
    db: AsyncSession,
    company_code: str,
    connection_id: int,
    run_id: str,
    gate: str,
    round: Optional[int] = None,
) -> List[KBHitlQueue]:
    """
    Load and lock pending blocking questions using FOR UPDATE for atomic gate answers.
    """
    stmt = (
        select(KBHitlQueue)
        .where(
            KBHitlQueue.company_code == company_code,
            KBHitlQueue.connection_id == connection_id,
            KBHitlQueue.run_id == run_id,
            KBHitlQueue.gate == gate,
            KBHitlQueue.status == "pending",
        )
        .with_for_update()
    )
    if round is not None:
        stmt = stmt.where(KBHitlQueue.round == round)

    result = await db.execute(stmt)
    return list(result.scalars().all())


async def get_pending_count(
    db: AsyncSession,
    company_code: str,
    connection_id: int,
    run_id: str,
    gate: Optional[str] = None,
) -> int:
    """Fast count of pending questions for scope."""
    stmt = (
        select(func.count(KBHitlQueue.id))
        .where(
            KBHitlQueue.company_code == company_code,
            KBHitlQueue.connection_id == connection_id,
            KBHitlQueue.run_id == run_id,
            KBHitlQueue.status == "pending",
        )
    )
    if gate is not None:
        stmt = stmt.where(KBHitlQueue.gate == gate)

    result = await db.execute(stmt)
    return result.scalar_one()


async def update_question_payload(
    db: AsyncSession,
    *,
    row_id: int,
    payload_json: str,
) -> None:
    """Update stored question payload (display rewrite persistence). Does NOT commit."""
    stmt = (
        update(KBHitlQueue)
        .where(KBHitlQueue.id == row_id)
        .values(payload_json=payload_json)
    )
    await db.execute(stmt)


async def get_question(
    db: AsyncSession,
    company_code: str,
    connection_id: int,
    run_id: str,
    question_id: str,
) -> Optional[KBHitlQueue]:
    """Fetch a single question by logical ID with scope validation."""
    stmt = (
        select(KBHitlQueue)
        .where(
            KBHitlQueue.company_code == company_code,
            KBHitlQueue.connection_id == connection_id,
            KBHitlQueue.run_id == run_id,
            KBHitlQueue.question_id == question_id,
        )
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


# ---------------------------------------------------------------------------
# UPDATE (Status transitions - no db.commit())
# ---------------------------------------------------------------------------

async def update_answer(
    db: AsyncSession,
    company_code: str,
    connection_id: int,
    run_id: str,
    question_id: str,
    answer_json: str,
    answered_by: Optional[int] = None,
) -> Optional[KBHitlQueue]:
    """
    Record the user's answer for a single question. Does NOT call db.commit().
    Flips status -> 'answered', saves answer_json, sets answered_at.
    """
    now = utcnow()
    stmt = (
        update(KBHitlQueue)
        .where(
            KBHitlQueue.company_code == company_code,
            KBHitlQueue.connection_id == connection_id,
            KBHitlQueue.run_id == run_id,
            KBHitlQueue.question_id == question_id,
            KBHitlQueue.status == "pending",
        )
        .values(
            status="answered",
            answer_json=answer_json,
            answered_by=answered_by,
            answered_at=now,
        )
    )
    await db.execute(stmt)
    return await get_question(db, company_code=company_code, connection_id=connection_id, run_id=run_id, question_id=question_id)


async def mark_skipped(
    db: AsyncSession,
    company_code: str,
    connection_id: int,
    run_id: str,
    gate: str,
) -> int:
    """Bulk-mark pending questions for a gate as skipped. Does NOT call db.commit()."""
    stmt = (
        update(KBHitlQueue)
        .where(
            KBHitlQueue.company_code == company_code,
            KBHitlQueue.connection_id == connection_id,
            KBHitlQueue.run_id == run_id,
            KBHitlQueue.gate == gate,
            KBHitlQueue.status == "pending",
        )
        .values(status="skipped")
    )
    result = await db.execute(stmt)
    return result.rowcount


async def mark_expired(
    db: AsyncSession,
    company_code: str,
    connection_id: int,
    run_id: str,
) -> int:
    """Bulk-mark pending questions for a run as expired. Does NOT call db.commit()."""
    stmt = (
        update(KBHitlQueue)
        .where(
            KBHitlQueue.company_code == company_code,
            KBHitlQueue.connection_id == connection_id,
            KBHitlQueue.run_id == run_id,
            KBHitlQueue.status == "pending",
        )
        .values(status="expired")
    )
    result = await db.execute(stmt)
    return result.rowcount
