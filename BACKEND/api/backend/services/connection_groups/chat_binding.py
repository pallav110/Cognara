"""Helpers for chat sessions bound to a connection group."""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from models import (
    ChatSession,
    Connection,
    ConnectionGroup,
    ConnectionGroupMember,
    User,
)
from services.connection_groups.relatedness import load_schema_fields

logger = logging.getLogger(__name__)


async def load_group_with_members(
    db: AsyncSession,
    group_id: int,
    *,
    user_id: Optional[int] = None,
) -> ConnectionGroup:
    stmt = (
        select(ConnectionGroup)
        .where(ConnectionGroup.id == group_id)
        .options(
            selectinload(ConnectionGroup.members).selectinload(ConnectionGroupMember.connection),
            selectinload(ConnectionGroup.join_edges),
        )
    )
    if user_id is not None:
        stmt = stmt.where(ConnectionGroup.user_id == user_id)
    group = (await db.execute(stmt)).scalar_one_or_none()
    if group is None:
        raise HTTPException(status_code=404, detail="Connection group not found")
    return group


# LangChain SQLDatabase can inspect these; Mongo cannot (SchemaOnly / Spice only).
_SQL_CAPABLE_ENGINES = frozenset({"mysql", "postgresql", "postgres"})


def _connection_engine(connection: Optional[Connection]) -> str:
    if connection is None:
        return ""
    return str(getattr(connection, "type", "") or "").lower()


def is_document_connection(connection: Optional[Connection]) -> bool:
    return _connection_engine(connection) == "document"


def pick_anchor_connection(group: ConnectionGroup) -> Optional[Connection]:
    """Pick chat anchor for pool/readiness.

    Prefer a SQL-capable member so ``ensure_connection_pool_and_langchain_db``
    succeeds. Mongo-as-primary previously set ``connection_error`` and the
    mini_explainer soft-refused with \"no data source connected\".
    """
    members = [
        m
        for m in (group.members or [])
        if m.connection is not None and not is_document_connection(m.connection)
    ]
    if not members:
        return None

    primary = next((m.connection for m in members if m.role == "primary"), None)
    if primary and _connection_engine(primary) in _SQL_CAPABLE_ENGINES:
        return primary

    sql_member = next(
        (
            m.connection
            for m in members
            if _connection_engine(m.connection) in _SQL_CAPABLE_ENGINES
        ),
        None,
    )
    if sql_member is not None:
        return sql_member

    if primary is not None:
        return primary
    return members[0].connection


def _live_member_connections(group: ConnectionGroup) -> List[Connection]:
    return [
        m.connection
        for m in group.members
        if m.connection is not None and int(getattr(m.connection, "is_deleted", 0) or 0) == 0
    ]


def list_member_connections(group: ConnectionGroup) -> List[Connection]:
    """Data members (SQL / Mongo). Document connectors are answered by the
    Proactive Engine's document branch, never by NL-SQL, Spice or relatedness."""
    return [c for c in _live_member_connections(group) if not is_document_connection(c)]


async def list_accessible_member_connections(
    db: AsyncSession,
    group: ConnectionGroup,
    *,
    current_user: User,
) -> List[Connection]:
    """Group members the caller may still query.

    Membership is not a grant. A connection's permissions are revocable, and
    ownership can change, so a group that was created while the user had
    access must stop using a member the moment that access is gone.

    Without this check the group kept querying a revoked member's KB and
    kept including it as a Spice dataset -- a cross-tenant read.
    """
    from utils.permissions import calculate_connection_permission

    allowed: List[Connection] = []
    for conn in _live_member_connections(group):
        try:
            permission = await calculate_connection_permission(current_user, conn, db)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[group] permission check failed for connection_id=%s: %s",
                getattr(conn, "id", None),
                exc,
            )
            continue
        if permission:
            allowed.append(conn)
    return allowed


async def list_accessible_document_members(
    db: AsyncSession,
    group: ConnectionGroup,
    *,
    current_user: User,
) -> List[Connection]:
    """Document members the caller may still query (see the note above)."""
    from utils.permissions import calculate_connection_permission

    allowed: List[Connection] = []
    for conn in _live_member_connections(group):
        if not is_document_connection(conn):
            continue
        try:
            permission = await calculate_connection_permission(current_user, conn, db)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[group] permission check failed for document connection_id=%s: %s",
                getattr(conn, "id", None),
                exc,
            )
            continue
        if permission:
            allowed.append(conn)
    return allowed


def list_document_members(group: ConnectionGroup) -> List[Connection]:
    return [c for c in _live_member_connections(group) if is_document_connection(c)]


def _group_anchor_id(group: ConnectionGroup) -> Optional[int]:
    """The id of the group's preferred anchor connection, if any."""
    anchor = pick_anchor_connection(group)
    return int(anchor.id) if anchor is not None else None


async def build_group_schema_card(
    db: AsyncSession,
    group: ConnectionGroup,
    *,
    max_fields_per_table: int = 40,
    connections: Optional[List[Connection]] = None,
) -> Dict[str, Any]:
    """Union of member schemas tagged by connection_id for the planner.

    `connections` restricts the card to a specific set of members. The
    caller passes the members the user may still access, so a revoked member
    does not reach the planner or the Spice dataset list.
    """
    members_out: List[Dict[str, Any]] = []
    for conn in (connections if connections is not None else list_member_connections(group)):
        fields = await load_schema_fields(db, conn)
        tables: Dict[str, List[Dict[str, Any]]] = {}
        for f in fields:
            tables.setdefault(f.table, []).append(
                {
                    "field": f.field,
                    "type": f.base_type,
                    "is_pk": f.is_pk,
                    "source": f.source,
                }
            )
        # Truncate wide tables
        trimmed = {
            t: cols[:max_fields_per_table]
            for t, cols in list(tables.items())[:80]
        }
        members_out.append(
            {
                "connection_id": int(conn.id),
                "connection_name": conn.connection_name,
                "engine": conn.type,
                "database": conn.database,
                "schema_name": conn.schema_name,
                "tables": trimmed,
            }
        )

    allowed_ids = {
        int(conn.id)
        for conn in (connections if connections is not None else list_member_connections(group))
        if getattr(conn, "id", None) is not None
    }
    edges = [
        {
            "from_connection_id": e.from_connection_id,
            "from_table": e.from_table,
            "from_field": e.from_field,
            "to_connection_id": e.to_connection_id,
            "to_table": e.to_table,
            "to_field": e.to_field,
            "direction": e.direction,
            "confidence": e.confidence,
            "status": e.status,
        }
        for e in (group.join_edges or [])
        if e.status in ("auto_approved", "user_confirmed")
        and int(e.from_connection_id) in allowed_ids
        and int(e.to_connection_id) in allowed_ids
    ]

    return {
        "group_id": group.id,
        "group_name": group.name,
        "status": group.status,
        "members": members_out,
        "join_edges": edges,
    }


def route_member_for_question(
    group: ConnectionGroup,
    question: str,
    *,
    schema_card: Optional[Dict[str, Any]] = None,
) -> Optional[Connection]:
    """
    Deterministic single-member router for v1.
    Prefer the member whose table/collection tokens appear in the question;
    fall back to primary, then first member.
    """
    q = (question or "").lower()
    connections = list_member_connections(group)
    if not connections:
        return None
    if len(connections) == 1:
        return connections[0]

    best: Optional[Connection] = None
    best_hits = -1
    card_members = (schema_card or {}).get("members") or []
    by_id = {int(m["connection_id"]): m for m in card_members if m.get("connection_id") is not None}

    for conn in connections:
        hits = 0
        name = str(getattr(conn, "connection_name", "") or "").lower()
        dbname = str(getattr(conn, "database", "") or "").lower()
        if name and name in q:
            hits += 3
        if dbname and dbname in q:
            hits += 2
        meta = by_id.get(int(conn.id)) or {}
        for table_name in (meta.get("tables") or {}).keys():
            t = str(table_name).lower()
            if t and t in q:
                hits += 2
        # Engine hints
        engine = str(getattr(conn, "type", "") or "").lower()
        if engine in q:
            hits += 1
        if hits > best_hits:
            best_hits = hits
            best = conn

    if best is not None and best_hits > 0:
        return best
    return pick_anchor_connection(group) or connections[0]


async def ensure_group_session(
    user_id: int,
    company_code: str,
    group: ConnectionGroup,
    session_id: Optional[Any],
    db: AsyncSession,
    request_id: Optional[str] = None,
) -> ChatSession:
    """Validate or create a chat session bound to a connection group."""
    company = str(company_code or "").strip()
    group_company = str(getattr(group, "company_code", "") or company).strip()
    if not company or group_company != company:
        raise HTTPException(status_code=409, detail="Conversation company scope does not match the group")
    if group.status not in ("active", "pending_metakb"):
        raise HTTPException(
            status_code=409,
            detail=f"Connection group is not chat-ready (status={group.status})",
        )

    if session_id is not None:
        try:
            target_id = int(session_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=404, detail="Chat session not found")
        result = await db.execute(
            select(ChatSession).where(
                ChatSession.id == target_id,
                ChatSession.user_id == user_id,
            )
        )
        session = result.scalar_one_or_none()
        if session is None:
            raise HTTPException(status_code=404, detail="Chat session not found")
        if getattr(session, "group_id", None) != group.id:
            raise HTTPException(status_code=409, detail="Conversation is bound to a different group")
        if str(getattr(session, "company_code", "") or "") != company:
            raise HTTPException(status_code=409, detail="Conversation company scope mismatch")
        return session

    anchor = pick_anchor_connection(group)
    new_session = ChatSession(
        user_id=user_id,
        connection_id=None,
        group_id=group.id,
        company_code=company,
        database_name=getattr(anchor, "database", None) if anchor else None,
        schema_name=getattr(anchor, "schema_name", None) if anchor else None,
        scope_status="ready",
        session_name=f"Group: {group.name}",
        is_active=1,
    )
    db.add(new_session)
    await db.flush()
    logger.info(
        "group_session_created request_id=%s session_id=%s group_id=%s user_id=%s",
        request_id or "-",
        new_session.id,
        group.id,
        user_id,
    )
    return new_session
