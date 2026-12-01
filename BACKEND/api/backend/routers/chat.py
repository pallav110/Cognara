from collections import defaultdict
from html import escape
import json
import math
import re
from datetime import datetime, timezone
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, delete, desc, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from config.database import get_db
from core.dependencies import get_current_user
from models import User, ChatSession, ChatMessage, Dashboard, DashboardWidget, Report, ReportWidget, DashboardChatSession, DashboardChatMessage, ReportChatMessage, Connection, Feedback
from utils.permissions import calculate_connection_permission
from schemas import (
    ChartAxesUpdateRequest,
    ChartTypeUpdateRequest,
    ChatMessageContextResponse,
    ChatMessageCreate,
    ChatMessageResponse,
    ChatSessionCreate,
    ChatSessionResponse,
    ChatSessionSearchMessageMatchResponse,
    ChatSessionSearchResponse,
    ChatSessionSearchSessionResponse,
    ChatSessionUpdate,
    DashboardSearchResult,
    DashboardWidgetSearchResult,
    MessageFeedbackSummary,
    ReportSearchResult,
    ReportWidgetSearchResult,
)
from utils.permissions import calculate_effective_permission

router = APIRouter(
    tags=["Chat Sessions"]
)


async def _get_scoped_chat_session(
    db: AsyncSession,
    *,
    session_id: int,
    current_user: User,
) -> ChatSession:
    row = (
        await db.execute(
            select(ChatSession, Connection)
            .outerjoin(Connection, Connection.id == ChatSession.connection_id)
            .where(ChatSession.id == session_id, ChatSession.user_id == current_user.id)
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Chat session not found")

    session, connection = row
    company = str(current_user.company_id or "")

    # Leftover engine sessions without a live connection row: company + ready is enough.
    if getattr(session, "session_kind", "standard") == "unified" and not session.connection_id and not session.group_id:
        if session.company_code != company or session.scope_status != "ready":
            raise HTTPException(status_code=409, detail="Conversation source scope is unavailable or has changed")
        return session

    # Group-bound sessions: validate group ownership / company, not single-connection scope.
    if getattr(session, "group_id", None):
        from models import ConnectionGroup

        group = (
            await db.execute(
                select(ConnectionGroup).where(
                    ConnectionGroup.id == session.group_id,
                    ConnectionGroup.user_id == current_user.id,
                )
            )
        ).scalar_one_or_none()
        if group is None:
            raise HTTPException(status_code=409, detail="Conversation source scope is unavailable or has changed")
        if session.company_code != company:
            raise HTTPException(status_code=409, detail="Conversation source scope is unavailable or has changed")
        if group.company_code and group.company_code != company:
            raise HTTPException(status_code=409, detail="Conversation source scope is unavailable or has changed")
        return session

    schema = str(getattr(connection, "schema_name", "") or "").strip() or None
    if (
        connection is None
        or session.scope_status != "ready"
        or session.company_code != company
        or (connection.company_code and connection.company_code != company)
        or session.database_name != connection.database
        or (str(session.schema_name or "").strip() or None) != schema
    ):
        raise HTTPException(status_code=409, detail="Conversation source scope is unavailable or has changed")
    return session


def _session_message_filters(session: ChatSession):
    """Group chats persist messages with connection_id=None; SQL NULL=NULL is unknown."""
    filters = [ChatMessage.session_id == session.id]
    if session.connection_id is not None and getattr(session, "group_id", None) is None:
        filters.append(ChatMessage.connection_id == session.connection_id)
    return filters


def _encode_jsonish_value(value):
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return str(value)


async def _feedback_by_message_ids(
    db: AsyncSession,
    message_ids: List[int],
    *,
    company_code: Optional[str],
    session_id: int,
    user_id: int,
) -> Dict[int, MessageFeedbackSummary]:
    if not message_ids:
        return {}

    stmt = (
        select(
            Feedback.message_id,
            Feedback.feedback_type,
            Feedback.user_comment,
        )
        .where(
            Feedback.company_id == (company_code or ""),
            Feedback.user_id == user_id,
            or_(Feedback.session_id == session_id, Feedback.session_id.is_(None)),
            Feedback.message_id.in_(message_ids),
        )
        .order_by(
            Feedback.message_id.asc(),
            Feedback.created_at.desc(),
            Feedback.id.desc(),
        )
    )

    try:
        rows = (await db.execute(stmt)).all()
    except SQLAlchemyError as exc:
        log_error(
            f"Feedback enrichment skipped for chat session {session_id}",
            exc,
        )
        return {}

    feedback_by_message: Dict[int, MessageFeedbackSummary] = {}
    for message_id, feedback_type, user_comment in rows:
        if message_id in feedback_by_message:
            continue
        if feedback_type not in ("satisfied", "not_satisfied"):
            continue
        feedback_by_message[message_id] = MessageFeedbackSummary(
            feedback_type=feedback_type,
            comment=user_comment,
        )
    return feedback_by_message


def _messages_with_feedback(
    messages,
    feedback_map: Dict[int, MessageFeedbackSummary],
) -> List[ChatMessageResponse]:
    return [
        ChatMessageResponse.from_orm(
            message,
            feedback=feedback_map.get(message.id),
        )
        for message in messages
    ]


def _decode_jsonish_value(value):
    if value is None:
        return None
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return value
    return value


def _normalize_search_terms(raw_query: str) -> List[str]:
    terms: List[str] = []
    seen = set()
    for raw_term in re.split(r"\s+", (raw_query or "").strip().lower()):
        term = raw_term.strip()
        if not term or term in seen:
            continue
        seen.add(term)
        terms.append(term)
        if len(terms) >= 8:
            break
    return terms


def _to_like_pattern(term: str) -> str:
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"

def _build_term_match_regex(terms: List[str]) -> Optional[re.Pattern[str]]:
    if not terms:
        return None
    escaped_terms = sorted((re.escape(term) for term in terms), key=len, reverse=True)
    return re.compile("|".join(escaped_terms), re.IGNORECASE)


def _highlight_text_html(value: Optional[str], terms: List[str]) -> Optional[str]:
    if value is None:
        return None

    regex = _build_term_match_regex(terms)
    if regex is None:
        return escape(value)

    chunks: List[str] = []
    cursor = 0
    for match in regex.finditer(value):
        start, end = match.span()
        if start > cursor:
            chunks.append(escape(value[cursor:start]))
        chunks.append(f"<mark>{escape(value[start:end])}</mark>")
        cursor = end
    if cursor < len(value):
        chunks.append(escape(value[cursor:]))
    return "".join(chunks)


def _build_search_excerpt(
    value: Optional[str],
    terms: List[str],
    *,
    radius: int = 80,
) -> tuple[str, str]:
    raw_value = value or ""
    if not raw_value:
        return "", ""

    lowered = raw_value.lower()
    match_positions = [lowered.find(term) for term in terms if term and lowered.find(term) >= 0]
    if not match_positions:
        excerpt = raw_value[: radius * 2].strip()
        if len(raw_value) > len(excerpt):
            excerpt = f"{excerpt}..."
        return excerpt, _highlight_text_html(excerpt, terms) or ""

    start_index = max(min(match_positions) - radius, 0)
    end_index = min(max(match_positions) + radius + max(len(term) for term in terms), len(raw_value))
    excerpt = raw_value[start_index:end_index].strip()
    if start_index > 0:
        excerpt = f"...{excerpt}"
    if end_index < len(raw_value):
        excerpt = f"{excerpt}..."
    return excerpt, _highlight_text_html(excerpt, terms) or excerpt


def _page_from_newer_count(newer_count: int, page_size: int) -> int:
    safe_page_size = max(int(page_size or 1), 1)
    safe_newer_count = max(int(newer_count or 0), 0)
    return (safe_newer_count // safe_page_size) + 1


def _empty_chat_session_search_response(query: str, page_size: int) -> ChatSessionSearchResponse:
    return ChatSessionSearchResponse(
        query=query,
        page_size=page_size,
        session_count=0,
        message_match_count=0,
        results=[],
    )

# Simple logging function (copied from main.py to maintain behavior)
def log_error(message: str, error: Exception = None):
    """Log error messages to console"""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if error:
        print(f"[{timestamp}] ERROR: {message} - {str(error)}")
    else:
        print(f"[{timestamp}] ERROR: {message}")

# Chat Session Endpoints

@router.post("/chat-sessions", response_model=ChatSessionResponse)
async def create_chat_session(
    session: ChatSessionCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Create a new chat session bound to a connection XOR a connection group."""
    try:
        has_connection = session.connection_id is not None
        has_group = session.group_id is not None
        if has_connection == has_group:
            raise HTTPException(
                status_code=400,
                detail="Provide exactly one of connection_id or group_id",
            )

        company_code = str(current_user.company_id or "")

        # Deactivate all other sessions for this user
        stmt = select(ChatSession).where(ChatSession.user_id == current_user.id)
        result = await db.execute(stmt)
        sessions = result.scalars().all()
        for s in sessions:
            s.is_active = 0

        if has_group:
            from models import ConnectionGroup, ConnectionGroupMember

            group_row = (
                await db.execute(
                    select(ConnectionGroup)
                    .where(
                        ConnectionGroup.id == session.group_id,
                        ConnectionGroup.user_id == current_user.id,
                    )
                    .options(
                        selectinload(ConnectionGroup.members).selectinload(
                            ConnectionGroupMember.connection
                        )
                    )
                )
            ).scalar_one_or_none()
            if group_row is None:
                raise HTTPException(status_code=404, detail="Connection group not found")
            if group_row.status not in ("active", "pending_metakb"):
                raise HTTPException(
                    status_code=409,
                    detail=f"Connection group is not chat-ready (status={group_row.status})",
                )
            if group_row.company_code and group_row.company_code != company_code:
                raise HTTPException(status_code=409, detail="Group company scope mismatch")

            from services.connection_groups.chat_binding import pick_anchor_connection

            anchor = pick_anchor_connection(group_row)

            new_session = ChatSession(
                user_id=current_user.id,
                session_name=session.session_name,
                connection_id=None,
                group_id=group_row.id,
                company_code=company_code,
                database_name=getattr(anchor, "database", None) if anchor else None,
                schema_name=getattr(anchor, "schema_name", None) if anchor else None,
                scope_status="ready",
            )
            db.add(new_session)
            await db.commit()
            await db.refresh(new_session)
            return ChatSessionResponse(
                id=new_session.id,
                session_name=new_session.session_name,
                connection_id=new_session.connection_id,
                group_id=new_session.group_id,
                company_code=new_session.company_code,
                database_name=new_session.database_name,
                schema_name=new_session.schema_name,
                scope_status=new_session.scope_status,
                created_at=new_session.created_at,
                updated_at=new_session.updated_at,
                is_active=new_session.is_active,
                is_playground=new_session.is_playground or 0,
                message_count=0,
            )

        conn_stmt = select(Connection).where(
            Connection.id == session.connection_id,
            Connection.is_deleted == 0,
        )
        connection = (await db.execute(conn_stmt)).scalar_one_or_none()
        if not connection:
            raise HTTPException(status_code=404, detail="Connection not found")
        permission = await calculate_connection_permission(current_user, connection, db)
        if not permission:
            raise HTTPException(status_code=403, detail="Access denied for this connection")
        if connection.company_code and connection.company_code != company_code:
            raise HTTPException(status_code=409, detail="Connection company scope mismatch")

        # Create new session
        new_session = ChatSession(
            user_id=current_user.id,
            session_name=session.session_name,
            connection_id=connection.id,
            group_id=None,
            company_code=company_code,
            database_name=connection.database,
            schema_name=connection.schema_name,
            scope_status="ready",
        )
        db.add(new_session)
        await db.commit()
        await db.refresh(new_session)
        
        return ChatSessionResponse.from_orm(new_session)
        
    except HTTPException:
        await db.rollback()
        raise
    except Exception as e:
        await db.rollback()
        log_error("Error creating chat session", e)
        raise HTTPException(status_code=500, detail="Failed to create chat session")

@router.get("/chat-sessions", response_model=List[ChatSessionResponse])
async def get_user_sessions(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get all chat sessions for the current user with message counts."""
    try:
        # Get message counts by session
        message_count_subquery = (
            select(
                ChatMessage.session_id,
                func.count(ChatMessage.id).label("message_count")
            )
            .group_by(ChatMessage.session_id)
            .subquery()
        )
        
        # Get sessions with message counts
        stmt = (
            select(ChatSession, message_count_subquery.c.message_count)
            .outerjoin(
                message_count_subquery,
                ChatSession.id == message_count_subquery.c.session_id
            )
            .where(ChatSession.user_id == current_user.id)
            .where(ChatSession.company_code == str(current_user.company_id or ""))
            .where(ChatSession.scope_status == "ready")
            .where(ChatSession.is_playground == 0)
            .where(ChatSession.parent_session_id.is_(None))
            .order_by(ChatSession.updated_at.desc())
        )
        
        result = await db.execute(stmt)
        sessions_with_counts = result.all()
        
        session_responses = []
        for session, count in sessions_with_counts:
            response = ChatSessionResponse.from_orm(session)
            response.message_count = count or 0
            session_responses.append(response)
        
        return session_responses
        
    except Exception as e:
        log_error("Error fetching chat sessions", e)
        raise HTTPException(status_code=500, detail="Failed to retrieve chat sessions")

@router.get("/chat-sessions/search", response_model=ChatSessionSearchResponse)
async def search_chat_sessions(
    query: str = Query(..., min_length=1, max_length=200, description="Search text for chat session names, user prompt content, dashboards, and reports."),
    limit: int = Query(20, ge=1, le=50, description="Maximum number of sessions/dashboards/reports to return each."),
    message_limit: int = Query(3, ge=1, le=10, description="Maximum number of matched messages/widgets to return per result."),
    page_size: int = Query(30, ge=1, le=100, description="Chat message page size used to calculate matched message page numbers."),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Search chat sessions, dashboards (by name and widget titles), and reports (by name and widget titles)."""
    try:
        terms = _normalize_search_terms(query)
        if not terms:
            raise HTTPException(status_code=400, detail="Search query must contain at least one non-empty term.")

        # --- Chat session search ---
        session_name_stmt = select(ChatSession.id).where(
            ChatSession.user_id == current_user.id,
            ChatSession.company_code == str(current_user.company_id or ""),
            ChatSession.scope_status == "ready",
            ChatSession.is_playground == 0,
            ChatSession.parent_session_id.is_(None),
        )
        for term in terms:
            session_name_stmt = session_name_stmt.where(
                func.lower(ChatSession.session_name).like(_to_like_pattern(term), escape="\\")
            )
        session_name_stmt = session_name_stmt.order_by(ChatSession.updated_at.desc()).limit(limit * 3)
        session_name_rows = (await db.execute(session_name_stmt)).scalars().all()
        session_name_match_ids = set(session_name_rows)

        message_match_stmt = (
            select(
                ChatMessage.session_id,
                func.count(ChatMessage.id).label("match_count"),
                func.max(ChatMessage.created_at).label("latest_match_at"),
            )
            .join(ChatSession, ChatSession.id == ChatMessage.session_id)
            .where(ChatSession.user_id == current_user.id)
            .where(ChatSession.company_code == str(current_user.company_id or ""))
            .where(ChatSession.scope_status == "ready")
            .where(ChatSession.is_playground == 0)
            .where(ChatSession.parent_session_id.is_(None))
            .where(
                or_(
                    ChatMessage.connection_id == ChatSession.connection_id,
                    ChatSession.group_id.is_not(None),
                    ChatSession.session_kind == "unified",
                )
            )
            .where(ChatMessage.message_type == "user")
        )
        for term in terms:
            message_match_stmt = message_match_stmt.where(
                func.lower(ChatMessage.content).like(_to_like_pattern(term), escape="\\")
            )
        message_match_stmt = (
            message_match_stmt
            .group_by(ChatMessage.session_id)
            .order_by(desc("latest_match_at"))
            .limit(limit * 5)
        )
        message_match_rows = (await db.execute(message_match_stmt)).all()
        message_match_summary = {
            row.session_id: {
                "match_count": int(row.match_count or 0),
                "latest_match_at": row.latest_match_at,
            }
            for row in message_match_rows
        }
        candidate_session_ids = list(session_name_match_ids | set(message_match_summary.keys()))

        # --- Dashboard search ---
        dashboard_name_stmt = select(Dashboard.id).where(Dashboard.user_id == current_user.id)
        for term in terms:
            dashboard_name_stmt = dashboard_name_stmt.where(
                func.lower(Dashboard.name).like(_to_like_pattern(term), escape="\\")
            )
        dashboard_name_stmt = dashboard_name_stmt.order_by(Dashboard.updated_at.desc()).limit(limit)
        dashboard_name_match_ids = set((await db.execute(dashboard_name_stmt)).scalars().all())

        dashboard_widget_stmt = (
            select(DashboardWidget.id, DashboardWidget.dashboard_id, DashboardWidget.title)
            .join(Dashboard, Dashboard.id == DashboardWidget.dashboard_id)
            .where(Dashboard.user_id == current_user.id)
        )
        for term in terms:
            dashboard_widget_stmt = dashboard_widget_stmt.where(
                func.lower(DashboardWidget.title).like(_to_like_pattern(term), escape="\\")
            )
        dashboard_widget_stmt = dashboard_widget_stmt.limit(limit * 5)
        dashboard_widget_rows = (await db.execute(dashboard_widget_stmt)).all()

        widget_matches_by_dashboard: dict = defaultdict(list)
        for row in dashboard_widget_rows:
            widget_matches_by_dashboard[row.dashboard_id].append(row)

        candidate_dashboard_ids = dashboard_name_match_ids | set(widget_matches_by_dashboard.keys())

        # --- Report search ---
        report_name_stmt = select(Report.id).where(Report.user_id == current_user.id)
        for term in terms:
            report_name_stmt = report_name_stmt.where(
                func.lower(Report.name).like(_to_like_pattern(term), escape="\\")
            )
        report_name_stmt = report_name_stmt.order_by(Report.updated_at.desc()).limit(limit)
        report_name_match_ids = set((await db.execute(report_name_stmt)).scalars().all())

        report_widget_stmt = (
            select(ReportWidget.id, ReportWidget.report_id, ReportWidget.title)
            .join(Report, Report.id == ReportWidget.report_id)
            .where(Report.user_id == current_user.id)
        )
        for term in terms:
            report_widget_stmt = report_widget_stmt.where(
                func.lower(ReportWidget.title).like(_to_like_pattern(term), escape="\\")
            )
        report_widget_stmt = report_widget_stmt.limit(limit * 5)
        report_widget_rows = (await db.execute(report_widget_stmt)).all()

        widget_matches_by_report: dict = defaultdict(list)
        for row in report_widget_rows:
            widget_matches_by_report[row.report_id].append(row)

        candidate_report_ids = report_name_match_ids | set(widget_matches_by_report.keys())

        if not candidate_session_ids and not candidate_dashboard_ids and not candidate_report_ids:
            return ChatSessionSearchResponse(
                query=query,
                page_size=page_size,
                session_count=0,
                message_match_count=0,
                results=[],
                dashboards=[],
                reports=[],
            )

        # --- Build chat session results ---
        results: List[ChatSessionSearchSessionResponse] = []
        total_message_match_count = 0

        if candidate_session_ids:
            message_count_subquery = (
                select(
                    ChatMessage.session_id,
                    func.count(ChatMessage.id).label("message_count"),
                )
                .group_by(ChatMessage.session_id)
                .subquery()
            )

            session_stmt = (
                select(ChatSession, message_count_subquery.c.message_count)
                .outerjoin(
                    message_count_subquery,
                    ChatSession.id == message_count_subquery.c.session_id,
                )
                .where(ChatSession.id.in_(candidate_session_ids))
            )
            session_rows = (await db.execute(session_stmt)).all()

            session_payloads = []
            for session, message_count in session_rows:
                latest_match_at = message_match_summary.get(session.id, {}).get("latest_match_at")
                session_payloads.append(
                    {
                        "session": session,
                        "message_count": int(message_count or 0),
                        "session_name_match": session.id in session_name_match_ids,
                        "message_match_count": int(message_match_summary.get(session.id, {}).get("match_count", 0)),
                        "latest_match_at": latest_match_at or session.updated_at,
                    }
                )

            session_payloads.sort(
                key=lambda item: (
                    item["latest_match_at"] or item["session"].updated_at,
                    item["session_name_match"],
                    item["session"].updated_at,
                    item["session"].id,
                ),
                reverse=True,
            )
            selected_payloads = session_payloads[:limit]

            matched_messages_by_session = defaultdict(list)
            for payload in selected_payloads:
                session = payload["session"]
                if payload["message_match_count"] <= 0:
                    continue

                message_alias = aliased(ChatMessage)
                newer_count_subquery = (
                    select(func.count(ChatMessage.id))
                    .where(ChatMessage.session_id == message_alias.session_id)
                    .where(
                        or_(
                            ChatMessage.created_at > message_alias.created_at,
                            and_(
                                ChatMessage.created_at == message_alias.created_at,
                                ChatMessage.id > message_alias.id,
                            ),
                        )
                    )
                    .correlate(message_alias)
                    .scalar_subquery()
                )

                matched_message_stmt = select(
                    message_alias,
                    newer_count_subquery.label("newer_count"),
                ).where(
                    message_alias.session_id == session.id,
                    message_alias.message_type == "user",
                )
                for term in terms:
                    matched_message_stmt = matched_message_stmt.where(
                        func.lower(message_alias.content).like(_to_like_pattern(term), escape="\\")
                    )
                matched_message_stmt = (
                    matched_message_stmt
                    .order_by(message_alias.created_at.desc(), message_alias.id.desc())
                    .limit(message_limit)
                )
                matched_messages = (await db.execute(matched_message_stmt)).all()
                matched_messages_by_session[session.id].extend(matched_messages)

            for payload in selected_payloads:
                session = payload["session"]
                session_messages = matched_messages_by_session.get(session.id, [])
                message_match_count = payload["message_match_count"]
                total_message_match_count += message_match_count

                results.append(
                    ChatSessionSearchSessionResponse(
                        session_id=session.id,
                        session_name=session.session_name,
                        highlighted_session_name=(
                            _highlight_text_html(session.session_name, terms)
                            if payload["session_name_match"]
                            else None
                        ),
                        connection_id=session.connection_id,
                        updated_at=session.updated_at,
                        message_count=payload["message_count"],
                        session_name_match=payload["session_name_match"],
                        message_match_count=message_match_count,
                        matched_messages=[
                            ChatSessionSearchMessageMatchResponse(
                                message_id=message.id,
                                session_id=message.session_id,
                                message_type=message.message_type,
                                created_at=message.created_at,
                                excerpt=_build_search_excerpt(message.content, terms)[0],
                                highlighted_excerpt=_build_search_excerpt(message.content, terms)[1],
                                message_page=_page_from_newer_count(newer_count, page_size),
                            )
                            for message, newer_count in session_messages
                        ],
                    )
                )

        # --- Build dashboard results ---
        dashboard_results: List[DashboardSearchResult] = []
        if candidate_dashboard_ids:
            dashboard_rows = (
                await db.execute(
                    select(Dashboard)
                    .where(Dashboard.id.in_(candidate_dashboard_ids))
                    .where(Dashboard.user_id == current_user.id)
                    .order_by(Dashboard.updated_at.desc())
                )
            ).scalars().all()

            for dashboard in dashboard_rows:
                name_match = dashboard.id in dashboard_name_match_ids
                matched_widgets = widget_matches_by_dashboard.get(dashboard.id, [])
                dashboard_results.append(
                    DashboardSearchResult(
                        dashboard_id=dashboard.id,
                        dashboard_name=dashboard.name,
                        highlighted_dashboard_name=(
                            _highlight_text_html(dashboard.name, terms) if name_match else None
                        ),
                        updated_at=dashboard.updated_at,
                        name_match=name_match,
                        widget_match_count=len(matched_widgets),
                        matched_widgets=[
                            DashboardWidgetSearchResult(
                                widget_id=w.id,
                                widget_title=w.title,
                                highlighted_widget_title=_highlight_text_html(w.title, terms),
                            )
                            for w in matched_widgets[:message_limit]
                        ],
                    )
                )
            dashboard_results.sort(
                key=lambda d: (d.name_match, d.updated_at),
                reverse=True,
            )
            dashboard_results = dashboard_results[:limit]

        # --- Build report results ---
        report_results: List[ReportSearchResult] = []
        if candidate_report_ids:
            report_rows = (
                await db.execute(
                    select(Report)
                    .where(Report.id.in_(candidate_report_ids))
                    .where(Report.user_id == current_user.id)
                    .order_by(Report.updated_at.desc())
                )
            ).scalars().all()

            for report in report_rows:
                name_match = report.id in report_name_match_ids
                matched_widgets = widget_matches_by_report.get(report.id, [])
                report_results.append(
                    ReportSearchResult(
                        report_id=report.id,
                        report_name=report.name,
                        highlighted_report_name=(
                            _highlight_text_html(report.name, terms) if name_match else None
                        ),
                        updated_at=report.updated_at,
                        name_match=name_match,
                        widget_match_count=len(matched_widgets),
                        matched_widgets=[
                            ReportWidgetSearchResult(
                                widget_id=w.id,
                                widget_title=w.title,
                                highlighted_widget_title=_highlight_text_html(w.title, terms),
                            )
                            for w in matched_widgets[:message_limit]
                        ],
                    )
                )
            report_results.sort(
                key=lambda r: (r.name_match, r.updated_at),
                reverse=True,
            )
            report_results = report_results[:limit]

        return ChatSessionSearchResponse(
            query=query,
            page_size=page_size,
            session_count=len(results),
            message_match_count=total_message_match_count,
            results=results,
            dashboards=dashboard_results,
            reports=report_results,
        )

    except HTTPException:
        raise
    except Exception as e:
        log_error("Error searching chat sessions", e)
        raise HTTPException(status_code=500, detail="Failed to search chat sessions")

@router.delete("/chat-sessions/{session_id}")
async def delete_chat_session(
    session_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Delete a chat session and all its messages."""
    session = await _get_scoped_chat_session(db, session_id=session_id, current_user=current_user)
    
    try:
        # Delete all messages first
        await db.execute(
            delete(ChatMessage).where(ChatMessage.session_id == session_id)
        )
        
        # Delete the session
        await db.delete(session)
        await db.commit()
        
        return {"message": "Chat session deleted successfully"}
        
    except Exception as e:
        await db.rollback()
        log_error(f"Error deleting session {session_id}", e)
        raise HTTPException(status_code=500, detail="Failed to delete chat session")

@router.put("/chat-sessions/{session_id}", response_model=ChatSessionResponse)
async def update_chat_session(
    session_id: int,
    request: ChatSessionUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Update a chat session's name."""
    # Find and verify session ownership
    stmt = select(ChatSession).where(
        ChatSession.id == session_id,
        ChatSession.user_id == current_user.id
    )
    result = await db.execute(stmt)
    session = result.scalar_one_or_none()
    
    if not session:
        raise HTTPException(status_code=404, detail="Chat session not found.")
    
    try:
        # Update the session name
        session.session_name = request.session_name
        session.updated_at = datetime.now(timezone.utc)
        
        await db.commit()
        await db.refresh(session)
        
        # Get message count
        count_stmt = select(func.count()).select_from(ChatMessage).where(
            ChatMessage.session_id == session.id
        )
        count_result = await db.execute(count_stmt)
        message_count = count_result.scalar()
        
        response = ChatSessionResponse.from_orm(session)
        response.message_count = message_count
        
        return response
        
    except Exception as e:
        await db.rollback()
        log_error(f"Error updating chat session {session_id}", e)
        raise HTTPException(status_code=500, detail="Failed to update chat session.")

@router.get("/chat-sessions/{session_id}/messages")
async def get_session_messages(
    session_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    page: int = Query(1, ge=1, description="Page number, 1-indexed"),
    limit: int = Query(30, ge=1, le=100, description="Number of messages per page")
):
    """Get paginated messages for a specific chat session."""
    session = await _get_scoped_chat_session(db, session_id=session_id, current_user=current_user)
    
    try:
        # Get total message count
        count_stmt = select(func.count()).select_from(ChatMessage).where(
            *_session_message_filters(session),
        )
        count_result = await db.execute(count_stmt)
        total_messages = count_result.scalar()
        
        # Get paginated messages
        stmt = (
            select(ChatMessage)
            .where(*_session_message_filters(session))
            .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
            .offset((page - 1) * limit)
            .limit(limit)
        )
        result = await db.execute(stmt)
        messages = result.scalars().all()
        messages.reverse()

        feedback_map = await _feedback_by_message_ids(
            db,
            [message.id for message in messages],
            company_code=current_user.company_id,
            session_id=session_id,
            user_id=current_user.id,
        )
        message_responses = _messages_with_feedback(messages, feedback_map)
        
        return {
            "messages": message_responses,
            "pagination": {
                "page": page,
                "limit": limit,
                "total_messages": total_messages,
                "total_pages": math.ceil(total_messages / limit) if total_messages > 0 else 1
            }
        }
        
    except HTTPException:
        raise
    except Exception as e:
        log_error("Error fetching chat messages", e)
        raise HTTPException(status_code=500, detail="Could not retrieve chat messages")

@router.get("/chat-sessions/{session_id}/messages/{message_id}/context", response_model=ChatMessageContextResponse)
async def get_session_message_context(
    session_id: int,
    message_id: int,
    before: int = Query(15, ge=0, le=50, description="Number of earlier messages to include."),
    after: int = Query(15, ge=0, le=50, description="Number of later messages to include."),
    page_size: int = Query(30, ge=1, le=100, description="Chat message page size used to calculate the focus page."),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return a focused window of messages around a matched search message."""
    session = await _get_scoped_chat_session(db, session_id=session_id, current_user=current_user)

    message_stmt = select(ChatMessage).where(
        ChatMessage.id == message_id,
        *_session_message_filters(session),
    )
    message_result = await db.execute(message_stmt)
    focus_message = message_result.scalar_one_or_none()

    if not focus_message:
        raise HTTPException(status_code=404, detail="Message not found in this chat session")

    try:
        total_messages_stmt = select(func.count()).select_from(ChatMessage).where(
            *_session_message_filters(session),
        )
        total_messages = int((await db.execute(total_messages_stmt)).scalar() or 0)

        newer_count_stmt = (
            select(func.count(ChatMessage.id))
            .where(*_session_message_filters(session))
            .where(
                or_(
                    ChatMessage.created_at > focus_message.created_at,
                    and_(
                        ChatMessage.created_at == focus_message.created_at,
                        ChatMessage.id > focus_message.id,
                    ),
                )
            )
        )
        newer_count = int((await db.execute(newer_count_stmt)).scalar() or 0)

        older_stmt = (
            select(ChatMessage)
            .where(*_session_message_filters(session))
            .where(
                or_(
                    ChatMessage.created_at < focus_message.created_at,
                    and_(
                        ChatMessage.created_at == focus_message.created_at,
                        ChatMessage.id < focus_message.id,
                    ),
                )
            )
            .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
            .limit(before + 1)
        )
        older_messages = (await db.execute(older_stmt)).scalars().all()
        has_more_before = len(older_messages) > before
        older_messages = older_messages[:before]
        older_messages.reverse()

        newer_stmt = (
            select(ChatMessage)
            .where(*_session_message_filters(session))
            .where(
                or_(
                    ChatMessage.created_at > focus_message.created_at,
                    and_(
                        ChatMessage.created_at == focus_message.created_at,
                        ChatMessage.id > focus_message.id,
                    ),
                )
            )
            .order_by(ChatMessage.created_at.asc(), ChatMessage.id.asc())
            .limit(after + 1)
        )
        newer_messages = (await db.execute(newer_stmt)).scalars().all()
        has_more_after = len(newer_messages) > after
        newer_messages = newer_messages[:after]

        ordered_messages = older_messages + [focus_message] + newer_messages
        feedback_map = await _feedback_by_message_ids(
            db,
            [message.id for message in ordered_messages],
            company_code=current_user.company_id,
            session_id=session_id,
            user_id=current_user.id,
        )
        return ChatMessageContextResponse(
            session_id=session_id,
            focus_message_id=message_id,
            focus_page=_page_from_newer_count(newer_count, page_size),
            page_size=page_size,
            total_messages=total_messages,
            total_pages=math.ceil(total_messages / page_size) if total_messages > 0 else 1,
            has_more_before=has_more_before,
            has_more_after=has_more_after,
            messages=_messages_with_feedback(ordered_messages, feedback_map),
        )

    except HTTPException:
        raise
    except Exception as e:
        log_error("Error fetching message context", e)
        raise HTTPException(status_code=500, detail="Could not retrieve message context")

@router.post("/chat-sessions/{session_id}/messages", response_model=ChatMessageResponse)
async def add_message(
    session_id: int,
    message: ChatMessageCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Add a message to a chat session."""
    session = await _get_scoped_chat_session(db, session_id=session_id, current_user=current_user)
    if message.session_id != session_id:
        raise HTTPException(status_code=409, detail="Message session does not match the request path")
    if message.connection_id is not None and message.connection_id != session.connection_id:
        raise HTTPException(status_code=409, detail="Message connection does not match the conversation")
    
    try:
        # Create new message
        new_message = ChatMessage(
            session_id=session_id,
            message_type=message.message_type,
            content=message.content,
            chart_data=_encode_jsonish_value(message.chart_data),
            thought_process=_encode_jsonish_value(message.thought_process),
            interrupt_type=message.interrupt_type,
            planner_payload=_encode_jsonish_value(message.planner_payload),
            planner_answers=_encode_jsonish_value(message.planner_answers),
            steps_log=_encode_jsonish_value(message.steps_log),
            connection_id=session.connection_id,
            table_name=message.table_name,
            prompt=message.prompt,
            request_time=message.request_time
        )
        db.add(new_message)
        
        # Update session timestamp
        session.updated_at = datetime.now(timezone.utc)
        
        await db.commit()
        await db.refresh(new_message)
        
        return ChatMessageResponse.from_orm(new_message)
        
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        log_error("Error adding message", e)
        raise HTTPException(status_code=500, detail="Failed to add message")


@router.put("/chat-sessions/{session_id}/messages/{message_id}/chart-type")
async def update_chat_message_chart_type(
    session_id: int,
    message_id: int,
    request: ChartTypeUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Update chart type inside chat_messages.chart_data for a specific message."""
    session_stmt = select(ChatSession).where(
        ChatSession.id == session_id,
        ChatSession.user_id == current_user.id,
    )
    session = (await db.execute(session_stmt)).scalar_one_or_none()
    if not session:
        raise HTTPException(status_code=404, detail="Chat session not found")

    message_stmt = select(ChatMessage).where(
        ChatMessage.id == message_id,
        ChatMessage.session_id == session_id,
    )
    chat_message = (await db.execute(message_stmt)).scalar_one_or_none()
    if not chat_message:
        raise HTTPException(status_code=404, detail="Chat message not found")

    try:
        payload = {}
        parsed_chart_data = _decode_jsonish_value(chat_message.chart_data)
        if isinstance(parsed_chart_data, dict):
            payload = parsed_chart_data
        elif isinstance(parsed_chart_data, list):
            payload = {"data": parsed_chart_data}

        payload["type"] = request.chart_type
        chat_message.chart_data = _encode_jsonish_value(payload)
        session.updated_at = datetime.now(timezone.utc)

        await db.commit()
        await db.refresh(chat_message)

        return {
            "message": "Chart type updated successfully",
            "message_id": chat_message.id,
            "session_id": chat_message.session_id,
            "chart_type": request.chart_type,
            "chart_data": payload,
        }
    except Exception as e:
        await db.rollback()
        log_error(f"Error updating chart type for message {message_id}", e)
        raise HTTPException(status_code=500, detail="Failed to update chart type")


@router.put("/chat-sessions/{session_id}/messages/{message_id}/chart-axes")
async def update_chat_message_chart_axes(
    session_id: int,
    message_id: int,
    request: ChartAxesUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Update x_axis/y_axis inside chat_messages.chart_data for a specific message."""
    if request.x_axis is None and request.y_axis is None:
        raise HTTPException(status_code=400, detail="At least one of 'x_axis' or 'y_axis' is required")

    session_stmt = select(ChatSession).where(
        ChatSession.id == session_id,
        ChatSession.user_id == current_user.id,
    )
    session = (await db.execute(session_stmt)).scalar_one_or_none()
    if not session:
        raise HTTPException(status_code=404, detail="Chat session not found")

    message_stmt = select(ChatMessage).where(
        ChatMessage.id == message_id,
        ChatMessage.session_id == session_id,
    )
    chat_message = (await db.execute(message_stmt)).scalar_one_or_none()
    if not chat_message:
        raise HTTPException(status_code=404, detail="Chat message not found")

    try:
        payload = {}
        parsed_chart_data = _decode_jsonish_value(chat_message.chart_data)
        if isinstance(parsed_chart_data, dict):
            payload = parsed_chart_data
        elif isinstance(parsed_chart_data, list):
            payload = {"data": parsed_chart_data}

        if request.x_axis is not None:
            payload["x_axis"] = request.x_axis
        if request.y_axis is not None:
            payload["y_axis"] = request.y_axis

        chat_message.chart_data = _encode_jsonish_value(payload)
        session.updated_at = datetime.now(timezone.utc)

        await db.commit()
        await db.refresh(chat_message)

        return {
            "message": "Chart axes updated successfully",
            "message_id": chat_message.id,
            "session_id": chat_message.session_id,
            "x_axis": payload.get("x_axis"),
            "y_axis": payload.get("y_axis"),
            "chart_data": payload,
        }
    except Exception as e:
        await db.rollback()
        log_error(f"Error updating chart axes for message {message_id}", e)
        raise HTTPException(status_code=500, detail="Failed to update chart axes")

@router.get("/dashboards/{dashboard_id}/chat-messages")
async def get_dashboard_chat_messages(
    dashboard_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    page: int = Query(1, ge=1, description="Page number, 1-indexed"),
    limit: int = Query(30, ge=1, le=100, description="Number of messages per page")
):
    """Retrieve paginated chat messages for a specific dashboard."""
    # Verify dashboard ownership/access
    result = await db.execute(
        select(Dashboard).where(Dashboard.id == dashboard_id)
    )
    dashboard = result.scalar_one_or_none()
    if not dashboard:
        raise HTTPException(status_code=404, detail="Dashboard not found.")
        
    permission = await calculate_effective_permission(current_user, dashboard, db)
    if not permission:
        raise HTTPException(status_code=403, detail="Access denied.")


    # Scope messages to the current user's own session.
    # Each user on a shared dashboard has their own DashboardChatSession
    # (enforced by the unique constraint on dashboard_id + user_id).
    session_result = await db.execute(
        select(DashboardChatSession).where(
            DashboardChatSession.dashboard_id == dashboard_id,
            DashboardChatSession.user_id == current_user.id
        )
    )
    user_session = session_result.scalar_one_or_none()

    # If the user has never chatted on this dashboard, return an empty history.
    if not user_session:
        return {
            "messages": [],
            "pagination": {
                "page": page,
                "limit": limit,
                "total_messages": 0,
                "total_pages": 1
            }
        }

    # Get total count scoped to this user's session
    count_stmt = select(func.count()).select_from(DashboardChatMessage).where(
        DashboardChatMessage.session_id == user_session.id
    )
    count_result = await db.execute(count_stmt)
    total_messages = count_result.scalar()

    # Get paginated messages scoped to this user's session, ordered by created_at DESC and id DESC
    stmt = (
        select(DashboardChatMessage)
        .where(DashboardChatMessage.session_id == user_session.id)
        .order_by(DashboardChatMessage.created_at.desc(), DashboardChatMessage.id.desc())
        .offset((page - 1) * limit)
        .limit(limit)
    )
    result = await db.execute(stmt)
    chat_messages = result.scalars().all()

    messages = [
        {
            "id": msg.id,
            "message_type": msg.message_type,
            "content": msg.content,
            "created_at": msg.created_at.isoformat() if msg.created_at else None
        }
        for msg in chat_messages
    ]

    return {
        "messages": messages,
        "pagination": {
            "page": page,
            "limit": limit,
            "total_messages": total_messages,
            "total_pages": math.ceil(total_messages / limit) if total_messages > 0 else 1
        }
    }

@router.get("/reports/{report_id}/chat-messages")
async def get_report_chat_messages(
    report_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    page: int = Query(1, ge=1, description="Page number, 1-indexed"),
    limit: int = Query(30, ge=1, le=100, description="Number of messages per page")
):
    """Retrieve paginated chat messages for a specific report."""
    # Verify report ownership
    result = await db.execute(
        select(Report).where(
            Report.id == report_id,
            Report.user_id == current_user.id
        )
    )
    report = result.scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found.")
    
    # Get total count
    count_stmt = select(func.count()).select_from(ReportChatMessage).where(
        ReportChatMessage.report_id == report_id
    )
    count_result = await db.execute(count_stmt)
    total_messages = count_result.scalar()
    
    # Get paginated messages ordered by created_at DESC and id DESC (tie-breaker)
    stmt = (
        select(ReportChatMessage)
        .where(ReportChatMessage.report_id == report_id)
        .order_by(ReportChatMessage.created_at.desc(), ReportChatMessage.id.desc())
        .offset((page - 1) * limit)
        .limit(limit)
    )
    result = await db.execute(stmt)
    chat_messages = result.scalars().all()
    chat_messages.reverse()
    
    messages = [
        {
            "id": msg.id,
            "message_type": msg.message_type,
            "content": msg.content,
            "created_at": msg.created_at.isoformat() if msg.created_at else None
        }
        for msg in chat_messages
    ]
    
    return {
        "messages": messages,
        "pagination": {
            "page": page,
            "limit": limit,
            "total_messages": total_messages,
            "total_pages": math.ceil(total_messages / limit) if total_messages > 0 else 1
        }
    }
