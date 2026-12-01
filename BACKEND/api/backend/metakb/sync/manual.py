"""Manual MetaKB sync request helpers."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from metakb.constants import MetaKBEventType, MetaKBSyncMode
from metakb.storage.catalog_repository import ensure_catalog_for_connection
from metakb.storage.identity import is_metakb_auto_sync_allowed, is_metakb_supported_connection
from metakb.storage.outbox_repository import count_pending_outbox_for_connection, enqueue_event
from metakb.storage.run_repository import get_active_run_for_catalog, get_latest_run_for_catalog
from models import Connection, MetaKBSyncRun


@dataclass
class ManualSyncRequestResult:
    catalog_id: int
    requested_mode: str
    sync_trigger: str
    deduplicated: bool
    enqueued: bool
    sync_active: bool
    sync_pending: bool
    active_run: Optional[MetaKBSyncRun] = None
    latest_run: Optional[MetaKBSyncRun] = None
    outbox_id: Optional[int] = None


def resolve_manual_sync_mode(mode: str | None) -> tuple[str, str]:
    """Return (requested_mode, sync_trigger) for a manual sync API call."""
    normalized = str(mode or "").strip().lower()
    if normalized in {"", "schema", "metadata_analyze", "metadata-analyze"}:
        return MetaKBSyncMode.METADATA_ANALYZE.value, "manual_schema"
    if normalized in {"full", "manual_full"}:
        return MetaKBSyncMode.FULL.value, "manual_full"
    raise ValueError(
        "Unsupported sync mode. Use default schema sync or mode=full for manual full sync."
    )


async def request_manual_metakb_sync(
    db: AsyncSession,
    *,
    connection: Connection,
    mode: str | None = None,
    now: Any | None = None,
) -> ManualSyncRequestResult:
    """Enqueue manual sync work or return the active/pending run without duplicating."""
    if not is_metakb_supported_connection(connection):
        raise ValueError("Connection engine is not supported by MetaKB")
    if not is_metakb_auto_sync_allowed(connection, now=now):
        raise ValueError("Connection is not eligible for MetaKB sync")

    company_code = connection.company_code
    if not company_code:
        raise ValueError("Connection company_code is required")

    requested_mode, sync_trigger = resolve_manual_sync_mode(mode)
    catalog = await ensure_catalog_for_connection(db, connection)
    if not int(catalog.is_active or 0):
        raise ValueError("MetaKB catalog is inactive")

    catalog_id = int(catalog.id)
    active_run = await get_active_run_for_catalog(db, catalog_id)
    if active_run is not None:
        return ManualSyncRequestResult(
            catalog_id=catalog_id,
            requested_mode=str(active_run.requested_mode or requested_mode),
            sync_trigger=sync_trigger,
            deduplicated=True,
            enqueued=False,
            sync_active=True,
            sync_pending=True,
            active_run=active_run,
            latest_run=active_run,
        )

    pending_outbox = await count_pending_outbox_for_connection(
        db,
        company_code=company_code,
        connection_id=int(connection.id),
    )
    if pending_outbox > 0:
        latest_run = await get_latest_run_for_catalog(db, catalog_id)
        return ManualSyncRequestResult(
            catalog_id=catalog_id,
            requested_mode=requested_mode,
            sync_trigger=sync_trigger,
            deduplicated=True,
            enqueued=False,
            sync_active=False,
            sync_pending=True,
            latest_run=latest_run,
        )

    mutation_token = f"manual:{connection.id}:{requested_mode}:{uuid.uuid4().hex}"
    row = await enqueue_event(
        db,
        event_type=MetaKBEventType.MANUAL_SYNC.value,
        company_code=company_code,
        connection_id=int(connection.id),
        mutation_token=mutation_token,
        payload={
            "requested_mode": requested_mode,
            "sync_trigger": sync_trigger,
        },
        database_id=catalog_id,
    )
    if row is None:
        latest_run = await get_latest_run_for_catalog(db, catalog_id)
        return ManualSyncRequestResult(
            catalog_id=catalog_id,
            requested_mode=requested_mode,
            sync_trigger=sync_trigger,
            deduplicated=True,
            enqueued=False,
            sync_active=False,
            sync_pending=True,
            latest_run=latest_run,
        )

    return ManualSyncRequestResult(
        catalog_id=catalog_id,
        requested_mode=requested_mode,
        sync_trigger=sync_trigger,
        deduplicated=False,
        enqueued=True,
        sync_active=False,
        sync_pending=True,
        outbox_id=int(row.id),
    )
