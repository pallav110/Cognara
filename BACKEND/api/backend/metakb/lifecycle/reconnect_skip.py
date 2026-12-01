"""Skip redundant MetaKB sync on connection_reconnected lifecycle events."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from metakb.constants import MetaKBEventType, MetaKBOutboxStatus
from models import Connection, MetaKBEventOutbox


async def _has_pending_connection_created_outbox(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    exclude_outbox_id: int | None = None,
) -> bool:
    stmt = select(MetaKBEventOutbox.id).where(
        MetaKBEventOutbox.company_code == company_code,
        MetaKBEventOutbox.connection_id == connection_id,
        MetaKBEventOutbox.event_type == MetaKBEventType.CONNECTION_CREATED.value,
        MetaKBEventOutbox.status.in_(
            [MetaKBOutboxStatus.PENDING.value, MetaKBOutboxStatus.CLAIMED.value]
        ),
    )
    if exclude_outbox_id is not None:
        stmt = stmt.where(MetaKBEventOutbox.id != exclude_outbox_id)
    result = await db.execute(stmt.limit(1))
    return result.scalar_one_or_none() is not None


async def _has_processed_connection_created_outbox(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
) -> bool:
    result = await db.execute(
        select(MetaKBEventOutbox.id)
        .where(
            MetaKBEventOutbox.company_code == company_code,
            MetaKBEventOutbox.connection_id == connection_id,
            MetaKBEventOutbox.event_type == MetaKBEventType.CONNECTION_CREATED.value,
            MetaKBEventOutbox.status == MetaKBOutboxStatus.PROCESSED.value,
        )
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def should_skip_connection_reconnected_sync(
    db: AsyncSession,
    *,
    row: MetaKBEventOutbox,
    connection: Connection,
    catalog: Any | None,
) -> tuple[bool, str]:
    """
    Return (skip, reason) for stacked reconnect work after connection create.

    Does not block legitimate reconnect sync after pause/outage (health_version > 1).
    """
    if row.event_type != MetaKBEventType.CONNECTION_RECONNECTED.value:
        return False, ""

    company_code = row.company_code
    connection_id = int(row.connection_id)

    if await _has_pending_connection_created_outbox(
        db,
        company_code=company_code,
        connection_id=connection_id,
        exclude_outbox_id=int(row.id),
    ):
        return True, "pending_connection_created"

    if catalog is None:
        return False, ""

    completed_generation = int(getattr(catalog, "completed_generation", 0) or 0)
    if completed_generation < 1:
        return False, ""

    health_version = int(getattr(connection, "health_version", 0) or 0)
    if health_version != 1:
        return False, ""

    if await _has_processed_connection_created_outbox(
        db,
        company_code=company_code,
        connection_id=connection_id,
    ):
        return True, "redundant_post_create_reconnect"

    return False, ""
