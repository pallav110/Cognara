"""
Admin Audit Router

Provides admin-only endpoints to query and inspect audit logs.
"""
import json
import logging
from typing import Any, Dict, Optional, List
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select, and_, func
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import get_db
from core.dependencies import get_current_user
from models import AuditLog, User

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Admin Audit"])


class AuditLogResponse(BaseModel):
    id: int
    user_id: Optional[int]
    user_name: Optional[str] = None
    action_type: str
    resource_type: str
    resource_id: int
    timestamp: Optional[str]
    before_state: Optional[Dict[str, Any]]
    after_state: Optional[Dict[str, Any]]
    module_name: Optional[str]
    operation_status: Optional[str]
    error_message: Optional[str]
    request_metadata: Optional[Dict[str, Any]]
    created_at: Optional[str]

    class Config:
        from_attributes = True


class AuditLogListResponse(BaseModel):
    total: int
    items: List[AuditLogResponse]


class ResourceActivityEntry(BaseModel):
    user_name: Optional[str]
    action: str
    resource_type: str
    resource_name: Optional[str]
    timestamp: Optional[str]


def _parse_iso(dt_str: Optional[str]) -> Optional[datetime]:
    if not dt_str:
        return None
    try:
        return datetime.fromisoformat(dt_str)
    except Exception:
        return None


@router.get("/admin/audit-logs", response_model=AuditLogListResponse)
async def list_audit_logs(
    user_id: Optional[int] = Query(None),
    resource_type: Optional[str] = Query(None),
    action_type: Optional[str] = Query(None),
    module_name: Optional[str] = Query(None),
    from_ts: Optional[str] = Query(None),
    to_ts: Optional[str] = Query(None),
    limit: int = Query(100, le=1000),
    offset: int = Query(0),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List audit logs with optional filters (admin access only)."""
    if not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required")

    logger.info("Admin %s requested audit logs list", current_user.id)

    clauses = []
    if user_id is not None:
        clauses.append(AuditLog.user_id == user_id)
    if resource_type:
        clauses.append(AuditLog.resource_type == resource_type)
    if action_type:
        clauses.append(AuditLog.action_type == action_type)
    if module_name:
        clauses.append(AuditLog.module_name == module_name)

    from_dt = _parse_iso(from_ts)
    to_dt = _parse_iso(to_ts)
    if from_dt:
        clauses.append(AuditLog.timestamp >= from_dt)
    if to_dt:
        clauses.append(AuditLog.timestamp <= to_dt)

    where_clause = and_(*clauses) if clauses else None

    count_stmt = select(func.count()).select_from(AuditLog)
    if where_clause is not None:
        count_stmt = count_stmt.where(where_clause)
    total = (await db.execute(count_stmt)).scalar_one()

    stmt = select(AuditLog).options(selectinload(AuditLog.user))
    if where_clause is not None:
        stmt = stmt.where(where_clause)
    stmt = stmt.order_by(AuditLog.timestamp.desc()).limit(limit).offset(offset)

    result = await db.execute(stmt)
    logs = result.scalars().all()

    items: List[AuditLogResponse] = []
    for l in logs:
        try:
            before = json.loads(l.before_state) if l.before_state else None
        except Exception:
            before = None
        try:
            after = json.loads(l.after_state) if l.after_state else None
        except Exception:
            after = None
        try:
            req = json.loads(l.request_metadata) if l.request_metadata else None
        except Exception:
            req = None

        items.append(AuditLogResponse(
            id=l.id,
            user_id=l.user_id,
            user_name=(l.user.name or l.user.username) if l.user else None,
            action_type=l.action_type,
            resource_type=l.resource_type,
            resource_id=l.resource_id,
            timestamp=l.timestamp.isoformat() if l.timestamp else None,
            before_state=before,
            after_state=after,
            module_name=l.module_name,
            operation_status=l.operation_status,
            error_message=l.error_message,
            request_metadata=req,
            created_at=l.created_at.isoformat() if l.created_at else None,
        ))

    return AuditLogListResponse(total=total, items=items)


@router.get("/admin/audit-logs/{log_id}", response_model=AuditLogResponse)
async def get_audit_log(
    log_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Get a single audit log entry by id (admin only)."""
    if not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required")

    logger.info("Admin %s requested audit log %s", current_user.id, log_id)

    stmt = select(AuditLog).where(AuditLog.id == log_id)
    result = await db.execute(stmt)
    l = result.scalar_one_or_none()
    if not l:
        raise HTTPException(status_code=404, detail="Audit log not found")

    try:
        before = json.loads(l.before_state) if l.before_state else None
    except Exception:
        before = None
    try:
        after = json.loads(l.after_state) if l.after_state else None
    except Exception:
        after = None
    try:
        req = json.loads(l.request_metadata) if l.request_metadata else None
    except Exception:
        req = None

    return AuditLogResponse(
        id=l.id,
        user_id=l.user_id,
        user_name=(l.user.name or l.user.username) if l.user else None,
        action_type=l.action_type,
        resource_type=l.resource_type,
        resource_id=l.resource_id,
        timestamp=l.timestamp.isoformat() if l.timestamp else None,
        before_state=before,
        after_state=after,
        module_name=l.module_name,
        operation_status=l.operation_status,
        error_message=l.error_message,
        request_metadata=req,
        created_at=l.created_at.isoformat() if l.created_at else None,
    )


@router.get("/admin/resource-activity", response_model=List[ResourceActivityEntry])
async def get_resource_activity(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Returns a list of all CREATE and DELETE actions on dashboards and reports,
    with the name of the user who performed each action. Admin only.
    """
    if not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required")

    stmt = (
        select(AuditLog)
        .options(selectinload(AuditLog.user))
        .where(
            and_(
                AuditLog.resource_type.in_(["dashboard", "report"]),
                AuditLog.action_type.in_(["CREATE", "DELETE"]),
            )
        )
        .order_by(AuditLog.timestamp.desc())
    )

    result = await db.execute(stmt)
    logs = result.scalars().all()

    entries = []
    for l in logs:
        resource_name = None
        try:
            state = json.loads(l.after_state) if l.action_type == "CREATE" and l.after_state else \
                    json.loads(l.before_state) if l.action_type == "DELETE" and l.before_state else None
            if state:
                resource_name = state.get("name") or state.get("title")
        except Exception:
            pass

        entries.append(ResourceActivityEntry(
            user_name=(l.user.name or l.user.username) if l.user else None,
            action=l.action_type,
            resource_type=l.resource_type,
            resource_name=resource_name,
            timestamp=l.timestamp.isoformat() if l.timestamp else None,
        ))

    return entries
