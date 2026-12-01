"""MetaKB HTTP routes."""

from __future__ import annotations

import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import get_db
from metakb.errors import MetaKBError, MetaKBFieldValuesNotEligibleError
from metakb.field_values.service import (
    MetaKBFieldValuesFetchFailedError,
    get_or_create_full_field_values,
)
from metakb.lifecycle.events import enqueue_connection_schedule_changed
from metakb.scheduler.cron import parse_daily_cron
from metakb.schemas import (
    MetaKBFieldValuesResponse,
    MetaKBManualSyncResponse,
    MetaKBScheduleResponse,
    MetaKBScheduleUpdateRequest,
    MetaKBStatusResponse,
    MetaKBSyncRunSummary,
)
from metakb.settings import METAKB_ENABLED
from metakb.sync.manual import request_manual_metakb_sync
from metakb.storage.catalog_repository import (
    apply_catalog_schedule_config,
    ensure_catalog_for_connection,
    get_catalog_by_connection,
)
from metakb.storage.identity import is_metakb_supported_connection
from metakb.storage.outbox_repository import count_pending_outbox_for_connection
from metakb.storage.run_repository import get_active_run_for_catalog, get_latest_run_for_catalog
from metakb.warehouse_pool import ensure_warehouse_pool
from models import Connection, JevSchemaSnapshot, User
from routers.auth import get_current_user
from utils.permissions import calculate_connection_permission

router = APIRouter(tags=["MetaKB"])


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _metakb_http_error(exc: MetaKBError) -> HTTPException:
    status_code = status.HTTP_404_NOT_FOUND
    if exc.code in {"field_values_not_eligible", "warehouse_unavailable"}:
        status_code = status.HTTP_403_FORBIDDEN
    if exc.code == "field_values_fetch_failed":
        status_code = status.HTTP_502_BAD_GATEWAY
    return HTTPException(status_code=status_code, detail={"code": exc.code, "message": str(exc)})


async def _load_connection_for_metakb(
    db: AsyncSession,
    *,
    connection_id: int,
    current_user: User,
) -> tuple[Connection, str]:
    result = await db.execute(
        select(Connection).where(
            Connection.id == connection_id,
            Connection.is_deleted == 0,
        )
    )
    connection = result.scalar_one_or_none()
    if connection is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Connection not found")

    if current_user.company_id and not current_user.is_superadmin():
        if connection.company_code != current_user.company_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")

    permission = await calculate_connection_permission(current_user, connection, db)
    if not permission:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
    return connection, permission


def _require_metakb_manage_permission(permission: str) -> None:
    if permission != "delete":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Management permission required",
        )


def _run_summary(run) -> MetaKBSyncRunSummary | None:
    if run is None:
        return None
    return MetaKBSyncRunSummary(
        run_key=run.run_key,
        status=run.status,
        requested_mode=run.requested_mode,
        current_phase=run.current_phase,
        generation=int(run.generation or 0),
        attempt=int(run.attempt or 0),
        started_at=run.started_at,
        finished_at=run.finished_at,
        error_code=run.error_code,
        error_safe=run.error_safe,
    )


def _schedule_response(connection: Connection, catalog) -> MetaKBScheduleResponse:
    return MetaKBScheduleResponse(
        connection_id=int(connection.id),
        catalog_id=int(catalog.id) if catalog else None,
        metadata_schedule_cron=getattr(catalog, "metadata_schedule_cron", None) if catalog else None,
        field_values_schedule_cron=getattr(catalog, "field_values_schedule_cron", None)
        if catalog
        else None,
        next_metadata_sync_at=getattr(catalog, "next_metadata_sync_at", None) if catalog else None,
        next_field_values_sync_at=getattr(catalog, "next_field_values_sync_at", None)
        if catalog
        else None,
        is_full_sync=bool(catalog and int(catalog.is_full_sync or 0) == 1),
        agent_eager_values=bool(catalog and int(catalog.agent_eager_values or 0) == 1),
    )


@router.get(
    "/connections/{connection_id}/metakb/status",
    response_model=MetaKBStatusResponse,
)
async def get_metakb_status(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> MetaKBStatusResponse:
    connection, _permission = await _load_connection_for_metakb(
        db,
        connection_id=connection_id,
        current_user=current_user,
    )

    supported = is_metakb_supported_connection(connection)
    company_code = connection.company_code

    # Structure sync UI uses governed KB publish + JEV Luna snapshot only (not MetaKB catalog).
    jev_snapshot_status: str | None = None
    jev_structure_ready = False
    if company_code:
        jev_result = await db.execute(
            select(JevSchemaSnapshot).where(
                JevSchemaSnapshot.company_code == company_code,
                JevSchemaSnapshot.connection_id == connection_id,
            )
        )
        jev_row = jev_result.scalar_one_or_none()
        jev_status = getattr(jev_row, "status", None) if jev_row is not None else None
        if jev_status is not None:
            jev_snapshot_status = str(jev_status or "") or None
            jev_structure_ready = jev_snapshot_status == "ready"

    governed_kb_ready = False
    if company_code:
        try:
            from knowledge_base.governance.readiness_service import compute_connection_readiness

            readiness = await compute_connection_readiness(
                db,
                company_code=company_code,
                connection_id=connection_id,
            )
            governed_kb_ready = bool(readiness.nlsql_ready)
        except Exception:
            governed_kb_ready = False

    if governed_kb_ready:
        chat_structure_source = "kb_chat"
    elif jev_structure_ready:
        chat_structure_source = "jev_luna"
    else:
        chat_structure_source = "pending"

    structure_catalog_ready = governed_kb_ready or jev_structure_ready
    if governed_kb_ready and jev_structure_ready:
        structure_note = (
            "Governed KB is published — KB chat is available. "
            "JEV Luna snapshot is ready for schema-explorer fallback."
        )
    elif governed_kb_ready:
        structure_note = "Governed KB is published — KB chat is available."
    elif jev_structure_ready:
        structure_note = (
            "JEV Luna structure snapshot is ready for chat "
            "(schema explorer before governed KB publish)."
        )
    else:
        structure_note = (
            "Structure sync pending — use Sync structure to refresh metadata "
            "and compile the JEV Luna snapshot (independent of KB embeddings)."
        )

    manual_sync_action = "schema_refresh"
    conn_type = str(getattr(connection, "type", "") or "").lower()
    is_mongo = conn_type in {"mongodb", "mongo"}

    return MetaKBStatusResponse(
        enabled=METAKB_ENABLED,
        supported=supported,
        connection_id=connection_id,
        company_code=company_code,
        catalog_id=None,
        engine=conn_type if supported else None,
        initial_sync_status=None,
        current_generation=0,
        completed_generation=0,
        is_active=False,
        is_full_sync=False,
        agent_eager_values=False,
        metadata_schedule_cron=None,
        field_values_schedule_cron=None,
        last_metadata_sync_at=None,
        last_analyze_at=None,
        last_field_values_sync_at=None,
        next_metadata_sync_at=None,
        next_field_values_sync_at=None,
        sync_active=False,
        sync_pending=False,
        metakb_structure_ready=False,
        jev_structure_ready=jev_structure_ready,
        jev_snapshot_status=jev_snapshot_status,
        chat_structure_source=chat_structure_source,
        governed_kb_ready=governed_kb_ready,
        metakb_manual_sync_allowed=False,
        manual_sync_action=manual_sync_action,
        structure_catalog_ready=structure_catalog_ready,
        structure_note=structure_note,
        vector_kb_note=(
            "Optional KB vector embeddings are separate from structure sync and JEV Luna compile."
            if is_mongo
            else "Optional KB vector sync is independent of structure metadata refresh."
        ),
        latest_run=None,
        counters={},
        safe_error_code=None,
        safe_error_message=None,
    )


@router.get(
    "/connections/{connection_id}/metakb/schedule",
    response_model=MetaKBScheduleResponse,
)
async def get_metakb_schedule(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> MetaKBScheduleResponse:
    connection, _permission = await _load_connection_for_metakb(
        db,
        connection_id=connection_id,
        current_user=current_user,
    )
    if not is_metakb_supported_connection(connection):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Connection engine is not supported by MetaKB",
        )

    company_code = connection.company_code
    if not company_code:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Connection not found")

    catalog = await get_catalog_by_connection(
        db,
        company_code=company_code,
        connection_id=connection_id,
    )
    return _schedule_response(connection, catalog)


@router.put(
    "/connections/{connection_id}/metakb/schedule",
    response_model=MetaKBScheduleResponse,
)
async def update_metakb_schedule(
    connection_id: int,
    body: MetaKBScheduleUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> MetaKBScheduleResponse:
    if not METAKB_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MetaKB is disabled",
        )

    connection, permission = await _load_connection_for_metakb(
        db,
        connection_id=connection_id,
        current_user=current_user,
    )
    _require_metakb_manage_permission(permission)

    if not is_metakb_supported_connection(connection):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Connection engine is not supported by MetaKB",
        )

    if (
        body.metadata_schedule_cron is None
        and body.field_values_schedule_cron is None
        and body.is_full_sync is None
        and body.agent_eager_values is None
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least one schedule field must be provided",
        )

    for cron_value in (body.metadata_schedule_cron, body.field_values_schedule_cron):
        if cron_value is not None:
            try:
                parse_daily_cron(cron_value)
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=str(exc),
                ) from exc

    company_code = connection.company_code
    if not company_code:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Connection not found")

    catalog = await ensure_catalog_for_connection(db, connection)
    now = _utcnow()
    await apply_catalog_schedule_config(
        db,
        catalog,
        metadata_schedule_cron=body.metadata_schedule_cron,
        field_values_schedule_cron=body.field_values_schedule_cron,
        is_full_sync=body.is_full_sync,
        agent_eager_values=body.agent_eager_values,
        now=now,
    )

    mutation_token = (
        f"schedule:{connection.id}:"
        f"{catalog.metadata_schedule_cron}:"
        f"{catalog.field_values_schedule_cron}:"
        f"{int(catalog.is_full_sync or 0)}:"
        f"{int(catalog.agent_eager_values or 0)}"
    )
    payload = {
        "metadata_schedule_cron": catalog.metadata_schedule_cron,
        "field_values_schedule_cron": catalog.field_values_schedule_cron,
        "is_full_sync": bool(int(catalog.is_full_sync or 0) == 1),
        "agent_eager_values": bool(int(catalog.agent_eager_values or 0) == 1),
    }
    await enqueue_connection_schedule_changed(
        db,
        connection,
        mutation_token=mutation_token,
        payload=payload,
        database_id=int(catalog.id),
    )
    await db.commit()
    await db.refresh(catalog)

    return _schedule_response(connection, catalog)


@router.post(
    "/connections/{connection_id}/metakb/sync",
    response_model=MetaKBManualSyncResponse,
)
async def trigger_metakb_manual_sync(
    connection_id: int,
    mode: str | None = Query(
        default=None,
        description="Set to 'full' for manual full sync (metadata, analyze, sensitivity, FieldValues)",
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> MetaKBManualSyncResponse:
    """Request structure sync (Jev Luna compile) or optional legacy MetaKB full sync."""
    connection, permission = await _load_connection_for_metakb(
        db,
        connection_id=connection_id,
        current_user=current_user,
    )
    _require_metakb_manage_permission(permission)

    requested_mode = str(mode or "schema").strip().lower()
    if requested_mode != "full":
        from services.job_dispatcher import dispatch_connection_schema_refresh

        dispatch = await dispatch_connection_schema_refresh(
            connection_id=connection.id,
            connection_user_id=connection.user_id,
            requested_by_user_id=current_user.id,
        )
        enqueued = bool(dispatch.get("request_id"))
        return MetaKBManualSyncResponse(
            connection_id=connection_id,
            catalog_id=0,
            requested_mode="schema_refresh",
            sync_trigger="jev_luna_structure",
            deduplicated=bool(dispatch.get("already_active")),
            enqueued=enqueued,
            sync_active=enqueued,
            sync_pending=enqueued,
            run=None,
            outbox_id=None,
        )

    if not METAKB_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MetaKB is disabled",
        )

    try:
        result = await request_manual_metakb_sync(
            db,
            connection=connection,
            mode=mode,
            now=_utcnow(),
        )
    except ValueError as exc:
        message = str(exc)
        status_code = status.HTTP_400_BAD_REQUEST
        if "not eligible" in message.lower() or "inactive" in message.lower():
            status_code = status.HTTP_409_CONFLICT
        raise HTTPException(status_code=status_code, detail=message) from exc

    run = result.active_run or result.latest_run
    run_summary = _run_summary(run)

    if result.enqueued:
        await db.commit()
    else:
        await db.rollback()

    return MetaKBManualSyncResponse(
        connection_id=connection_id,
        catalog_id=result.catalog_id,
        requested_mode=result.requested_mode,
        sync_trigger=result.sync_trigger,
        deduplicated=result.deduplicated,
        enqueued=result.enqueued,
        sync_active=result.sync_active,
        sync_pending=result.sync_pending,
        run=run_summary,
        outbox_id=result.outbox_id,
    )


@router.get(
    "/connections/{connection_id}/metakb/fields/{field_id}/values",
    response_model=MetaKBFieldValuesResponse,
)
async def get_metakb_field_values(
    connection_id: int,
    field_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> MetaKBFieldValuesResponse:
    """Return cached or freshly fetched full FieldValues for one catalog field."""
    if not METAKB_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MetaKB is disabled",
        )

    connection, _permission = await _load_connection_for_metakb(
        db,
        connection_id=connection_id,
        current_user=current_user,
    )

    if not is_metakb_supported_connection(connection):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Connection engine is not supported by MetaKB",
        )

    company_code = connection.company_code
    if not company_code:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Connection not found")

    catalog = await get_catalog_by_connection(
        db,
        company_code=company_code,
        connection_id=connection_id,
    )
    if catalog is None or not int(catalog.is_active or 0):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MetaKB catalog not found")

    try:
        pool_info = await ensure_warehouse_pool(connection)
        field_values = await get_or_create_full_field_values(
            db,
            field_id=field_id,
            connection=connection,
            catalog=catalog,
            pool_info=pool_info,
        )
    except MetaKBFieldValuesNotEligibleError as exc:
        raise _metakb_http_error(exc) from exc
    except MetaKBFieldValuesFetchFailedError as exc:
        raise _metakb_http_error(exc) from exc
    except MetaKBError as exc:
        raise _metakb_http_error(exc) from exc

    return MetaKBFieldValuesResponse(
        field_id=int(field_values.field_id),
        values=list(field_values.values),
        has_more_values=bool(field_values.has_more_values),
        from_cache=bool(field_values.from_cache),
        warehouse_fetched=bool(field_values.warehouse_fetched),
    )
