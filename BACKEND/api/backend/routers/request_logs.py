"""
Request Lifecycle Logs API

Exposes the full request lifecycle (auth timing, agent-node timings, etc.)
stored by request_lifecycle_logger.py.  Admin-only.
"""

import json
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select, func, desc
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import get_db
from core.dependencies import require_admin
from models import RequestLifecycleLog, RequestLifecycleEvent, User

router = APIRouter(prefix="/request-logs", tags=["Observability"])


# ---------------------------------------------------------------------------
# Response schemas (inline dicts — no separate schema file needed)
# ---------------------------------------------------------------------------

def _fmt_event(ev: RequestLifecycleEvent) -> dict:
    return {
        "id":             ev.id,
        "event_type":     ev.event_type,
        "stage_name":     ev.stage_name,
        "sequence_order": ev.sequence_order,
        "start_time":     ev.start_time.isoformat() if ev.start_time else None,
        "end_time":       ev.end_time.isoformat() if ev.end_time else None,
        "duration_ms":    round(ev.duration_ms, 2) if ev.duration_ms is not None else None,
        "status":         ev.status,
        "error_message":  ev.error_message,
        "input":          _safe_parse(ev.input_json),
        "output":         _safe_parse(ev.output_json),
    }


def _fmt_log_summary(log: RequestLifecycleLog) -> dict:
    return {
        "id":           log.id,
        "request_id":   log.request_id,
        "user_id":      log.user_id,
        "endpoint":     log.endpoint,
        "method":       log.method,
        "query":        log.query,
        "company_code": log.company_code,
        "ip_address":   log.ip_address,
        "status_code":  log.status_code,
        "start_time":   log.start_time.isoformat() if log.start_time else None,
        "end_time":     log.end_time.isoformat() if log.end_time else None,
        "duration_ms":  round(log.duration_ms, 2) if log.duration_ms is not None else None,
        "event_count":  len(log.events) if log.events is not None else None,
    }


def _safe_parse(raw: Optional[str]) -> Optional[dict]:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return {"_raw": raw}


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.get("", summary="List request lifecycle logs")
async def list_request_logs(
    page: int = Query(1, ge=1, description="Page number (1-based)"),
    page_size: int = Query(50, ge=1, le=200, description="Results per page"),
    user_id: Optional[int] = Query(None, description="Filter by user ID"),
    company_code: Optional[str] = Query(None, description="Filter by company code"),
    endpoint: Optional[str] = Query(None, description="Filter by endpoint path (prefix match)"),
    status_code: Optional[int] = Query(None, description="Filter by HTTP status code"),
    from_dt: Optional[datetime] = Query(None, description="Start of time range (ISO 8601)"),
    to_dt: Optional[datetime] = Query(None, description="End of time range (ISO 8601)"),
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """
    Paginated list of request lifecycle logs with optional filters.

    Returns summary rows (without individual events).  Use
    `GET /request-logs/{request_id}` to fetch the full event timeline.
    """
    stmt = (
        select(RequestLifecycleLog)
        .options(selectinload(RequestLifecycleLog.events))
        .order_by(desc(RequestLifecycleLog.start_time))
    )

    # Tenant scope. `admin` is a per-company role, so a company admin is a
    # real caller here -- and the company filter was optional, so they could
    # read every tenant's request logs (which include the query text and
    # captured input/output). A company admin is now confined to their own
    # company; only a platform superadmin may read across tenants.
    caller_company = str(getattr(current_user, "company_id", "") or "").strip()
    is_platform_admin = bool(getattr(current_user, "is_superadmin", lambda: False)())
    if not is_platform_admin:
        if not caller_company:
            # No company to scope to -- refuse rather than leak everything.
            raise HTTPException(
                status_code=403,
                detail="A company scope is required to read request logs.",
            )
        stmt = stmt.where(RequestLifecycleLog.company_code == caller_company)
    elif company_code:
        stmt = stmt.where(RequestLifecycleLog.company_code == company_code)

    if user_id is not None:
        stmt = stmt.where(RequestLifecycleLog.user_id == user_id)
    if company_code and is_platform_admin:
        stmt = stmt.where(RequestLifecycleLog.company_code == company_code)
    if endpoint:
        stmt = stmt.where(RequestLifecycleLog.endpoint.startswith(endpoint))
    if status_code is not None:
        stmt = stmt.where(RequestLifecycleLog.status_code == status_code)
    if from_dt:
        stmt = stmt.where(RequestLifecycleLog.start_time >= from_dt)
    if to_dt:
        stmt = stmt.where(RequestLifecycleLog.start_time <= to_dt)

    # Count query (same filters without pagination)
    count_stmt = select(func.count()).select_from(stmt.subquery())
    total: int = (await db.execute(count_stmt)).scalar_one()

    offset = (page - 1) * page_size
    stmt = stmt.offset(offset).limit(page_size)
    rows = (await db.execute(stmt)).scalars().all()

    return {
        "total":     total,
        "page":      page,
        "page_size": page_size,
        "pages":     (total + page_size - 1) // page_size,
        "items":     [_fmt_log_summary(r) for r in rows],
    }


@router.get("/{request_id}", summary="Get full request lifecycle")
async def get_request_log(
    request_id: str,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """
    Retrieve the complete lifecycle for a single request — every stage event
    (auth verification, agent nodes, etc.) with its start/end times and
    captured input/output.
    """
    caller_company = str(getattr(current_user, "company_id", "") or "").strip()
    is_platform_admin = bool(getattr(current_user, "is_superadmin", lambda: False)())
    stmt = (
        select(RequestLifecycleLog)
        .where(RequestLifecycleLog.request_id == request_id)
        .options(selectinload(RequestLifecycleLog.events))
    )
    if not is_platform_admin:
        # Same tenant scope as the list endpoint: a company admin may only
        # read the logs of their own company.
        if not caller_company:
            raise HTTPException(
                status_code=403,
                detail="A company scope is required to read request logs.",
            )
        stmt = stmt.where(RequestLifecycleLog.company_code == caller_company)
    log = (await db.execute(stmt)).scalar_one_or_none()
    if log is None:
        raise HTTPException(status_code=404, detail=f"Request log '{request_id}' not found")

    return {
        "id":           log.id,
        "request_id":   log.request_id,
        "user_id":      log.user_id,
        "endpoint":     log.endpoint,
        "method":       log.method,
        "query":        log.query,
        "company_code": log.company_code,
        "ip_address":   log.ip_address,
        "status_code":  log.status_code,
        "start_time":   log.start_time.isoformat() if log.start_time else None,
        "end_time":     log.end_time.isoformat() if log.end_time else None,
        "duration_ms":  round(log.duration_ms, 2) if log.duration_ms is not None else None,
        "events":       [_fmt_event(ev) for ev in log.events],
    }
