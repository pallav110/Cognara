"""MetaKB lifecycle event helpers."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from metakb.constants import MetaKBEventType
from metakb.observability.step_logger import log_metakb_event
from metakb.settings import METAKB_ENABLED
from metakb.storage.identity import (
    connection_snapshot,
    is_metakb_eligible_for_lifecycle,
    visibility_scope_changed,
)
from metakb.storage.catalog_repository import ensure_catalog_for_connection
from metakb.storage.outbox_repository import cancel_pending_outbox_for_connection, enqueue_event
from sqlalchemy.ext.asyncio import AsyncSession


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _event_type_value(event_type: MetaKBEventType | str) -> str:
    if isinstance(event_type, MetaKBEventType):
        return event_type.value
    return str(event_type)


async def enqueue_connection_event(
    db: AsyncSession,
    connection: Any,
    event_type: MetaKBEventType | str,
    *,
    mutation_token: str,
    payload: dict | None = None,
    database_id: int | None = None,
) -> None:
    if not METAKB_ENABLED:
        return
    if not is_metakb_eligible_for_lifecycle(connection, _event_type_value(event_type)):
        return
    company_code = getattr(connection, "company_code", None)
    if not company_code:
        return

    row = await enqueue_event(
        db,
        event_type=_event_type_value(event_type),
        company_code=company_code,
        connection_id=int(connection.id),
        mutation_token=mutation_token,
        payload=payload,
        database_id=database_id,
    )
    if row is not None:
        await log_metakb_event(
            "lifecycle_event_enqueued",
            step="lifecycle.enqueue_event",
            event_type=_event_type_value(event_type),
            company_code=company_code,
            connection_id=int(connection.id),
            outbox_id=int(row.id),
            mutation_token=mutation_token,
        )


async def enqueue_connection_created(
    db: AsyncSession,
    connection: Any,
) -> None:
    if not METAKB_ENABLED:
        return
    if not is_metakb_eligible_for_lifecycle(
        connection,
        MetaKBEventType.CONNECTION_CREATED.value,
    ):
        return
    company_code = getattr(connection, "company_code", None)
    if not company_code:
        return

    catalog = await ensure_catalog_for_connection(db, connection)
    row = await enqueue_event(
        db,
        event_type=MetaKBEventType.CONNECTION_CREATED.value,
        company_code=company_code,
        connection_id=int(connection.id),
        mutation_token=f"create:{connection.id}",
        payload={"snapshot": connection_snapshot(connection)},
        database_id=int(catalog.id),
    )
    if row is not None:
        await log_metakb_event(
            "lifecycle_event_enqueued",
            step="lifecycle.enqueue_event",
            event_type=MetaKBEventType.CONNECTION_CREATED.value,
            company_code=company_code,
            connection_id=int(connection.id),
            outbox_id=int(row.id),
            mutation_token=f"create:{connection.id}",
            catalog_id=int(catalog.id),
        )


async def enqueue_connection_deleted(
    db: AsyncSession,
    connection: Any,
) -> None:
    await enqueue_connection_event(
        db,
        connection,
        MetaKBEventType.CONNECTION_DELETED,
        mutation_token=f"delete:{connection.id}",
    )


async def enqueue_connection_paused(
    db: AsyncSession,
    connection: Any,
) -> None:
    health_version = int(getattr(connection, "health_version", 0) or 0)
    await enqueue_connection_event(
        db,
        connection,
        MetaKBEventType.CONNECTION_PAUSED,
        mutation_token=f"pause:{connection.id}:{health_version}",
    )


async def enqueue_connection_reconnected(
    db: AsyncSession,
    connection: Any,
) -> None:
    if not METAKB_ENABLED:
        return
    if not is_metakb_eligible_for_lifecycle(
        connection,
        MetaKBEventType.CONNECTION_RECONNECTED.value,
    ):
        return
    company_code = getattr(connection, "company_code", None)
    if not company_code:
        return

    now = _utcnow()
    await cancel_pending_outbox_for_connection(
        db,
        company_code=company_code,
        connection_id=int(connection.id),
        reason_safe="Superseded by reconnect",
        now=now,
        event_types=[MetaKBEventType.CONNECTION_CREATED.value],
    )

    health_version = int(getattr(connection, "health_version", 0) or 0)
    await enqueue_connection_event(
        db,
        connection,
        MetaKBEventType.CONNECTION_RECONNECTED,
        mutation_token=f"reconnect:{connection.id}:{health_version}",
    )


async def enqueue_connection_schedule_changed(
    db: AsyncSession,
    connection: Any,
    *,
    mutation_token: str,
    payload: dict | None = None,
    database_id: int | None = None,
) -> None:
    await enqueue_connection_event(
        db,
        connection,
        MetaKBEventType.CONNECTION_SCHEDULE_CHANGED,
        mutation_token=mutation_token,
        payload=payload,
        database_id=database_id,
    )


async def enqueue_connection_update_events(
    db: AsyncSession,
    connection: Any,
    before: dict[str, Any],
    *,
    password_changed: bool,
) -> None:
    after = connection_snapshot(connection)
    if visibility_scope_changed(before, after):
        await enqueue_connection_event(
            db,
            connection,
            MetaKBEventType.CONNECTION_VISIBILITY_CHANGED,
            mutation_token=f"visibility:{connection.id}:{after['engine']}:{after['host']}:{after['port']}:{after['database']}:{after['username']}:{after['schema_name']}",
            payload={"before": before, "after": after},
        )
    elif password_changed:
        await enqueue_connection_event(
            db,
            connection,
            MetaKBEventType.CONNECTION_CREDENTIALS_CHANGED,
            mutation_token=f"credentials:{connection.id}:{after['health_version']}",
        )
