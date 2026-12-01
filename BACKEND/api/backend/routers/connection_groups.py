"""Connection groups API — create, evaluate, confirm, MetaKB ensure."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from config.database import get_db
from core.dependencies import get_current_user
from models import (
    Connection,
    ConnectionGroup,
    ConnectionGroupJoinEdge,
    ConnectionGroupMember,
    User,
)
from schemas import (
    ConnectionGroupAddMemberRequest,
    ConnectionGroupCreate,
    ConnectionGroupUpdateRequest,
    ConnectionGroupJoinEdgeConfirmRequest,
    ConnectionGroupJoinEdgeResponse,
    ConnectionGroupManualEdgeRequest,
    ConnectionGroupMemberResponse,
    ConnectionGroupResponse,
)
from services.connection_groups.evaluate import (
    add_manual_edge,
    confirm_edge,
    evaluate_group,
    reject_edge,
)
from services.connection_groups.metakb_ensure import ensure_group_metakb, member_metakb_readiness
from services.connection_groups.spice_sync import sync_runtime_spicepod_safe
from utils.permissions import calculate_connection_permission

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/connection-groups", tags=["Connection Groups"])


async def _sync_spicepod_after_group_change(db: AsyncSession) -> None:
    """Rebuild shared spicepod after membership changes (best-effort)."""
    result = await sync_runtime_spicepod_safe(db)
    status = result.get("status")
    if status == "ok":
        logger.info(
            "[connection_groups] spicepod sync ok datasets=%s groups=%s",
            result.get("datasets"),
            result.get("groups"),
        )
    elif status == "skipped":
        logger.debug(
            "[connection_groups] spicepod sync skipped reason=%s",
            result.get("reason"),
        )
    else:
        logger.warning("[connection_groups] spicepod sync result=%s", result)


def _schedule_spicepod_sync(background_tasks: Optional[BackgroundTasks]) -> None:
    """Rebuild the shared spicepod off the request path.

    The rebuild merges *every* group and reads every member's schema, which
    can live-probe each member database. Doing that inline made group
    create/add/remove wait on every other group's databases.

    The sync is best-effort and idempotent, so running it in the background
    changes nothing but the latency. When there is no background runner the
    sync is simply skipped -- the pod is rebuilt on the next change.
    """
    if background_tasks is None:
        return

    async def _run() -> None:
        from config.database import db_manager

        try:
            if db_manager.SessionLocal is None:
                await db_manager.initialize_connection()
            async with db_manager.SessionLocal() as session:
                await sync_runtime_spicepod_safe(session)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[connection_groups] background spicepod sync failed: %s", exc
            )

    background_tasks.add_task(_run)


def _parse_report(group: ConnectionGroup) -> Optional[Dict[str, Any]]:
    raw = getattr(group, "last_report_json", None)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"raw": raw}


def _parse_evidence(edge: ConnectionGroupJoinEdge) -> Optional[Dict[str, Any]]:
    raw = getattr(edge, "evidence_json", None)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


async def _serialize_group(
    db: AsyncSession,
    group: ConnectionGroup,
    current_user: User,
) -> ConnectionGroupResponse:
    members_out: List[ConnectionGroupMemberResponse] = []
    for m in group.members or []:
        conn = m.connection
        metakb_ready = None
        if conn is not None and str(getattr(conn, "type", "") or "").lower() != "document":
            try:
                st = await member_metakb_readiness(db, conn)
                metakb_ready = st.metadata_ready
            except Exception:
                metakb_ready = False
        members_out.append(
            ConnectionGroupMemberResponse(
                id=m.id,
                group_id=m.group_id,
                connection_id=m.connection_id,
                role=m.role,
                member_status=m.member_status,
                connection_name=getattr(conn, "connection_name", None) if conn else None,
                connection_type=getattr(conn, "type", None) if conn else None,
                metakb_ready=metakb_ready,
            )
        )

    edges_out = [
        ConnectionGroupJoinEdgeResponse(
            id=e.id,
            group_id=e.group_id,
            from_connection_id=e.from_connection_id,
            from_table=e.from_table,
            from_field=e.from_field,
            to_connection_id=e.to_connection_id,
            to_table=e.to_table,
            to_field=e.to_field,
            direction=e.direction,
            confidence=float(e.confidence or 0),
            method=e.method,
            status=e.status,
            evidence=_parse_evidence(e),
        )
        for e in (group.join_edges or [])
    ]

    return ConnectionGroupResponse(
        id=group.id,
        name=group.name,
        user_id=group.user_id,
        company_code=group.company_code,
        status=group.status,
        pre_score=group.pre_score,
        relatedness_score=group.relatedness_score,
        last_report=_parse_report(group),
        members=members_out,
        join_edges=edges_out,
        created_at=group.created_at,
        updated_at=group.updated_at,
    )


async def _get_owned_group(
    db: AsyncSession,
    group_id: int,
    current_user: User,
) -> ConnectionGroup:
    result = await db.execute(
        select(ConnectionGroup)
        .where(ConnectionGroup.id == group_id, ConnectionGroup.user_id == current_user.id)
        .options(
            selectinload(ConnectionGroup.members).selectinload(ConnectionGroupMember.connection),
            selectinload(ConnectionGroup.join_edges),
        )
    )
    group = result.scalar_one_or_none()
    if group is None:
        raise HTTPException(status_code=404, detail="Connection group not found")
    return group


async def _load_accessible_connection(
    db: AsyncSession,
    connection_id: int,
    current_user: User,
) -> Connection:
    result = await db.execute(
        select(Connection).where(
            Connection.id == connection_id,
            Connection.is_deleted == 0,
        )
    )
    conn = result.scalar_one_or_none()
    if conn is None:
        raise HTTPException(status_code=404, detail=f"Connection {connection_id} not found")

    perm = await calculate_connection_permission(current_user, conn, db)
    if not perm:
        raise HTTPException(status_code=403, detail=f"No access to connection {connection_id}")

    user_company = str(getattr(current_user, "company_id", "") or "").strip()
    conn_company = str(getattr(conn, "company_code", "") or "").strip()
    if user_company and conn_company and user_company != conn_company:
        raise HTTPException(
            status_code=403,
            detail="Connection belongs to a different company",
        )
    return conn


@router.get("", response_model=List[ConnectionGroupResponse])
async def list_connection_groups(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(ConnectionGroup)
        .where(ConnectionGroup.user_id == current_user.id)
        .options(
            selectinload(ConnectionGroup.members).selectinload(ConnectionGroupMember.connection),
            selectinload(ConnectionGroup.join_edges),
        )
        .order_by(ConnectionGroup.updated_at.desc())
    )
    groups = result.scalars().all()
    return [await _serialize_group(db, g, current_user) for g in groups]


@router.post("", response_model=ConnectionGroupResponse, status_code=status.HTTP_201_CREATED)
async def create_connection_group(
    payload: ConnectionGroupCreate,
    db: AsyncSession = Depends(get_db),
    background_tasks: BackgroundTasks = None,
    current_user: User = Depends(get_current_user),
):
    if len(payload.members) < 1:
        raise HTTPException(status_code=400, detail="At least one member connection is required")

    connections: List[Connection] = []
    for member in payload.members:
        connections.append(await _load_accessible_connection(db, member.connection_id, current_user))

    company_codes = {
        str(c.company_code or "").strip()
        for c in connections
        if str(c.company_code or "").strip()
    }
    if len(company_codes) > 1:
        raise HTTPException(
            status_code=400,
            detail="All connections in a group must share the same company_code",
        )
    company_code = next(iter(company_codes), getattr(current_user, "company_id", None))

    # First member is primary if not specified
    roles = []
    for idx, member in enumerate(payload.members):
        role = member.role if member.role in ("primary", "secondary") else "secondary"
        if idx == 0 and all(m.role != "primary" for m in payload.members):
            role = "primary"
        roles.append(role)

    group = ConnectionGroup(
        name=payload.name.strip(),
        user_id=current_user.id,
        company_code=company_code,
        status="draft",
    )
    db.add(group)
    await db.flush()

    seen = set()
    for member, role, conn in zip(payload.members, roles, connections):
        if conn.id in seen:
            continue
        seen.add(conn.id)
        db.add(
            ConnectionGroupMember(
                group_id=group.id,
                connection_id=conn.id,
                role=role,
                member_status="pending",
            )
        )
    await db.flush()

    await evaluate_group(db, group)
    await db.commit()
    _schedule_spicepod_sync(background_tasks)

    group = await _get_owned_group(db, group.id, current_user)
    return await _serialize_group(db, group, current_user)


@router.get("/{group_id}", response_model=ConnectionGroupResponse)
async def get_connection_group(
    group_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    group = await _get_owned_group(db, group_id, current_user)
    return await _serialize_group(db, group, current_user)


@router.patch("/{group_id}", response_model=ConnectionGroupResponse)
async def update_connection_group(
    group_id: int,
    payload: ConnectionGroupUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Rename a connection group.

    Renaming had no route at all, so a group could not be renamed once
    created -- the only way to change it was to delete it and create it
    again, losing its membership and status.
    """
    group = await _get_owned_group(db, group_id, current_user)
    name = (payload.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Group name cannot be empty.")
    group.name = name
    group.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(group)
    return await _serialize_group(db, group, current_user)


@router.delete("/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_connection_group(
    group_id: int,
    db: AsyncSession = Depends(get_db),
    background_tasks: BackgroundTasks = None,
    current_user: User = Depends(get_current_user),
):
    group = await _get_owned_group(db, group_id, current_user)
    # `chat_sessions.group_id` has no database-level foreign key -- the
    # migration left the constraint as an "ops concern" -- so the ORM's
    # `ondelete="SET NULL"` never fires. Detach the sessions here, or they
    # keep pointing at a group that no longer exists.
    try:
        from models import ChatSession

        await db.execute(
            update(ChatSession)
            .where(ChatSession.group_id == group_id)
            .values(group_id=None)
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[connection_groups] could not detach chat sessions for group_id=%s: %s",
            group_id,
            exc,
        )
    await db.delete(group)
    await db.commit()
    _schedule_spicepod_sync(background_tasks)
    return None


@router.post("/{group_id}/members", response_model=ConnectionGroupResponse)
async def add_group_member(
    group_id: int,
    payload: ConnectionGroupAddMemberRequest,
    db: AsyncSession = Depends(get_db),
    background_tasks: BackgroundTasks = None,
    current_user: User = Depends(get_current_user),
):
    group = await _get_owned_group(db, group_id, current_user)
    conn = await _load_accessible_connection(db, payload.connection_id, current_user)

    if group.company_code and conn.company_code and group.company_code != conn.company_code:
        raise HTTPException(status_code=400, detail="Connection company does not match group")

    existing_ids = {m.connection_id for m in group.members}
    if conn.id in existing_ids:
        raise HTTPException(status_code=400, detail="Connection is already a group member")

    role = payload.role if payload.role in ("primary", "secondary") else "secondary"
    db.add(
        ConnectionGroupMember(
            group_id=group.id,
            connection_id=conn.id,
            role=role,
            member_status="pending",
        )
    )
    await db.flush()
    await evaluate_group(db, group)
    await db.commit()
    _schedule_spicepod_sync(background_tasks)
    group = await _get_owned_group(db, group_id, current_user)
    return await _serialize_group(db, group, current_user)


@router.delete("/{group_id}/members/{connection_id}", response_model=ConnectionGroupResponse)
async def remove_group_member(
    group_id: int,
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    background_tasks: BackgroundTasks = None,
    current_user: User = Depends(get_current_user),
):
    group = await _get_owned_group(db, group_id, current_user)
    member = next((m for m in group.members if m.connection_id == connection_id), None)
    if member is None:
        raise HTTPException(status_code=404, detail="Member not found")
    await db.delete(member)
    # Drop edges touching this connection
    for edge in list(group.join_edges or []):
        if edge.from_connection_id == connection_id or edge.to_connection_id == connection_id:
            await db.delete(edge)
    await db.flush()
    await evaluate_group(db, group)
    await db.commit()
    _schedule_spicepod_sync(background_tasks)
    group = await _get_owned_group(db, group_id, current_user)
    return await _serialize_group(db, group, current_user)


@router.post("/{group_id}/evaluate", response_model=ConnectionGroupResponse)
async def reevaluate_group(
    group_id: int,
    db: AsyncSession = Depends(get_db),
    background_tasks: BackgroundTasks = None,
    current_user: User = Depends(get_current_user),
):
    group = await _get_owned_group(db, group_id, current_user)
    await evaluate_group(db, group)
    await db.commit()
    group = await _get_owned_group(db, group_id, current_user)
    return await _serialize_group(db, group, current_user)


@router.post("/{group_id}/ensure-metakb", response_model=ConnectionGroupResponse)
async def ensure_metakb(
    group_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    group = await _get_owned_group(db, group_id, current_user)
    if group.status == "rejected":
        raise HTTPException(status_code=400, detail="Rejected group cannot ensure MetaKB")
    if group.status not in ("pending_metakb", "active", "pending_confirm", "draft"):
        # allow retry from pending_metakb primarily
        pass

    connections = [m.connection for m in group.members if m.connection is not None]
    # Only ensure if relatedness already passed / confirmed
    approved_edges = [
        e
        for e in (group.join_edges or [])
        if e.status in ("auto_approved", "user_confirmed")
    ]
    if len(connections) >= 2 and not approved_edges and group.status not in ("active", "pending_metakb"):
        raise HTTPException(
            status_code=400,
            detail="Relatedness must pass or be confirmed before MetaKB ensure",
        )

    mkb = await ensure_group_metakb(db, connections)
    if mkb.all_ready:
        group.status = "active"
        for m in group.members:
            m.member_status = "active"
    else:
        group.status = "pending_metakb"
        ready = {s.connection_id: s.metadata_ready for s in mkb.members}
        for m in group.members:
            is_doc = str(getattr(m.connection, "type", "") or "").lower() == "document"
            m.member_status = "active" if (is_doc or ready.get(int(m.connection_id))) else "pending_metakb"

    report = _parse_report(group) or {}
    report.setdefault("stages", {})
    from services.connection_groups.metakb_ensure import statuses_to_dict

    report["stages"]["metakb"] = statuses_to_dict(mkb)
    group.last_report_json = json.dumps(report)
    await db.commit()
    # MetaKB ready → schema fields available for spicepod datasets.
    _schedule_spicepod_sync(background_tasks)
    group = await _get_owned_group(db, group_id, current_user)
    return await _serialize_group(db, group, current_user)


@router.post("/{group_id}/edges/confirm", response_model=ConnectionGroupResponse)
async def confirm_join_edge(
    group_id: int,
    payload: ConnectionGroupJoinEdgeConfirmRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    group = await _get_owned_group(db, group_id, current_user)
    try:
        await confirm_edge(db, group, payload.edge_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    await db.commit()
    group = await _get_owned_group(db, group_id, current_user)
    return await _serialize_group(db, group, current_user)


@router.post("/{group_id}/edges/reject", response_model=ConnectionGroupResponse)
async def reject_join_edge(
    group_id: int,
    payload: ConnectionGroupJoinEdgeConfirmRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    group = await _get_owned_group(db, group_id, current_user)
    try:
        await reject_edge(db, group, payload.edge_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    await db.commit()
    group = await _get_owned_group(db, group_id, current_user)
    return await _serialize_group(db, group, current_user)


@router.post("/{group_id}/edges/manual", response_model=ConnectionGroupResponse)
async def manual_join_edge(
    group_id: int,
    payload: ConnectionGroupManualEdgeRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    group = await _get_owned_group(db, group_id, current_user)
    try:
        await add_manual_edge(
            db,
            group,
            from_connection_id=payload.from_connection_id,
            from_table=payload.from_table.strip(),
            from_field=payload.from_field.strip(),
            to_connection_id=payload.to_connection_id,
            to_table=payload.to_table.strip(),
            to_field=payload.to_field.strip(),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await db.commit()
    group = await _get_owned_group(db, group_id, current_user)
    return await _serialize_group(db, group, current_user)
