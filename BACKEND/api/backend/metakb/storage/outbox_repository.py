"""MetaKB transactional lifecycle outbox repository."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from metakb.constants import MetaKBOutboxStatus
from metakb.settings import METAKB_OUTBOX_STALE_CLAIM_MINUTES
from metakb.storage.identity import build_idempotency_key
from models import MetaKBEventOutbox


def _outbox_claim_eligible(now: datetime, cutoff: datetime):
    return (
        (
            (MetaKBEventOutbox.status == MetaKBOutboxStatus.PENDING.value)
            & (
                MetaKBEventOutbox.next_attempt_at.is_(None)
                | (MetaKBEventOutbox.next_attempt_at <= now)
            )
        )
        | (
            (MetaKBEventOutbox.status == MetaKBOutboxStatus.CLAIMED.value)
            & MetaKBEventOutbox.locked_at.is_not(None)
            & (MetaKBEventOutbox.locked_at < cutoff)
        )
    )


async def enqueue_event(
    db: AsyncSession,
    *,
    event_type: str,
    company_code: str,
    connection_id: int,
    mutation_token: str,
    payload: dict[str, Any] | None = None,
    database_id: int | None = None,
) -> Optional[MetaKBEventOutbox]:
    idempotency_key = build_idempotency_key(
        company_code=company_code,
        connection_id=connection_id,
        event_type=event_type,
        mutation_token=mutation_token,
    )
    existing = await db.execute(
        select(MetaKBEventOutbox.id).where(
            MetaKBEventOutbox.idempotency_key == idempotency_key
        )
    )
    if existing.scalar_one_or_none() is not None:
        return None

    row = MetaKBEventOutbox(
        idempotency_key=idempotency_key,
        event_type=event_type,
        company_code=company_code,
        connection_id=connection_id,
        database_id=database_id,
        payload_json=json.dumps(payload or {}, sort_keys=True),
        status=MetaKBOutboxStatus.PENDING.value,
        attempts=0,
    )
    db.add(row)
    await db.flush()
    return row


async def claim_outbox_batch(
    db: AsyncSession,
    *,
    limit: int,
    worker_id: str,
    now: datetime,
    stale_timeout_minutes: int | None = None,
) -> list[MetaKBEventOutbox]:
    stale_minutes = (
        stale_timeout_minutes
        if stale_timeout_minutes is not None
        else METAKB_OUTBOX_STALE_CLAIM_MINUTES
    )
    cutoff = now - timedelta(minutes=stale_minutes)
    eligible = _outbox_claim_eligible(now, cutoff)
    ranked = (
        select(
            MetaKBEventOutbox.id.label("outbox_id"),
            func.row_number()
            .over(
                partition_by=(
                    MetaKBEventOutbox.company_code,
                    MetaKBEventOutbox.connection_id,
                ),
                order_by=MetaKBEventOutbox.created_at,
            )
            .label("connection_rank"),
        )
        .where(eligible)
        .subquery()
    )
    stmt = (
        select(MetaKBEventOutbox)
        .join(ranked, MetaKBEventOutbox.id == ranked.c.outbox_id)
        .where(ranked.c.connection_rank == 1)
        .order_by(MetaKBEventOutbox.created_at)
        .limit(limit)
        .with_for_update(of=MetaKBEventOutbox, skip_locked=True)
    )
    result = await db.execute(stmt)
    rows = list(result.scalars().all())
    for row in rows:
        row.status = MetaKBOutboxStatus.CLAIMED.value
        row.locked_at = now
        row.locked_by = worker_id
        row.attempts = int(row.attempts or 0) + 1
        row.next_attempt_at = None
    return rows


async def mark_outbox_processed(
    db: AsyncSession,
    row: MetaKBEventOutbox,
    *,
    processed_at: datetime,
) -> MetaKBEventOutbox:
    row.status = MetaKBOutboxStatus.PROCESSED.value
    row.processed_at = processed_at
    row.last_error_safe = None
    return row


async def mark_outbox_failed(
    db: AsyncSession,
    row: MetaKBEventOutbox,
    *,
    error_safe: str,
    next_attempt_at: datetime | None,
) -> MetaKBEventOutbox:
    row.status = MetaKBOutboxStatus.PENDING.value if next_attempt_at else MetaKBOutboxStatus.FAILED.value
    row.last_error_safe = error_safe[:512]
    row.next_attempt_at = next_attempt_at
    row.locked_at = None
    row.locked_by = None
    return row


async def count_claimed_outbox_older_than(
    db: AsyncSession,
    *,
    older_than: datetime,
) -> int:
    """Count claimed outbox rows whose lock timestamp is older than the cutoff."""
    result = await db.execute(
        select(MetaKBEventOutbox.id).where(
            MetaKBEventOutbox.status == MetaKBOutboxStatus.CLAIMED.value,
            MetaKBEventOutbox.locked_at.is_not(None),
            MetaKBEventOutbox.locked_at < older_than,
        )
    )
    return len(result.scalars().all())


async def has_pending_outbox_event(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    event_type: str,
) -> bool:
    result = await db.execute(
        select(MetaKBEventOutbox.id)
        .where(
            MetaKBEventOutbox.company_code == company_code,
            MetaKBEventOutbox.connection_id == connection_id,
            MetaKBEventOutbox.event_type == event_type,
            MetaKBEventOutbox.status.in_(
                [MetaKBOutboxStatus.PENDING.value, MetaKBOutboxStatus.CLAIMED.value]
            ),
        )
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def count_pending_outbox_for_connection(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
) -> int:
    result = await db.execute(
        select(MetaKBEventOutbox.id).where(
            MetaKBEventOutbox.company_code == company_code,
            MetaKBEventOutbox.connection_id == connection_id,
            MetaKBEventOutbox.status.in_(
                [MetaKBOutboxStatus.PENDING.value, MetaKBOutboxStatus.CLAIMED.value]
            ),
        )
    )
    return len(result.scalars().all())


async def cancel_pending_outbox_for_connection(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    reason_safe: str,
    now: datetime,
    exclude_outbox_id: int | None = None,
    event_types: list[str] | None = None,
) -> int:
    """Mark pending/claimed outbox rows failed so they are not dispatched again."""
    stmt = select(MetaKBEventOutbox).where(
        MetaKBEventOutbox.company_code == company_code,
        MetaKBEventOutbox.connection_id == connection_id,
        MetaKBEventOutbox.status.in_(
            [MetaKBOutboxStatus.PENDING.value, MetaKBOutboxStatus.CLAIMED.value]
        ),
    )
    if event_types:
        stmt = stmt.where(MetaKBEventOutbox.event_type.in_(event_types))
    if exclude_outbox_id is not None:
        stmt = stmt.where(MetaKBEventOutbox.id != exclude_outbox_id)

    result = await db.execute(stmt)
    rows = list(result.scalars().all())
    for row in rows:
        row.status = MetaKBOutboxStatus.FAILED.value
        row.last_error_safe = reason_safe[:512]
        row.processed_at = now
        row.next_attempt_at = None
        row.locked_at = None
        row.locked_by = None
    return len(rows)
