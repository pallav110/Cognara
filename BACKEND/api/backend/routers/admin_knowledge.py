from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

logger = logging.getLogger(__name__)

from config.database import get_db
from core.dependencies import get_current_user
from models import (
    ChatMessage,
    CompanyConfig,
    CompanyConfigDocument,
    Connection,
    ConnectionTablePreference,
    Feedback,
    OrganizationOnboardingProfile,
    User,
    WorkCategoryDocument,
)
from schemas import (
    AdminContributionsResponse,
    AdminFeedbackConnectionSummaryRebuildResponse,
    AdminFeedbackConnectionSummaryResponse,
    AdminKnowledgeFeedbackItemResponse,
    AdminKnowledgeFeedbackListResponse,
    AdminKnowledgeOverviewResponse,
    AdminKnowledgeReviewRequest,
    AdminKnowledgeSummaryResponse,
    AdminKnowledgeUserListItemResponse,
    AdminKnowledgeUserListResponse,
    ContributionFeedbackGroupResponse,
    ContributionFeedbackSummaryResponse,
    ContributionUserItemResponse,
)
from services.feedback_summary_service import get_connection_feedback_summary_admin
from services.admin_knowledge_health import (
    build_company_knowledge_gauges,
    build_trend_from_gauges,
    classify_feedback_improvement_type,
    classify_feedback_priority,
)
from services.feedback_rules import update_rule
from services.job_dispatcher import (
    dispatch_feedback_graph_update,
    dispatch_feedback_regenerate,
    dispatch_feedback_summary_rebuild,
)
from services.agent_connection_utils import check_connection_liveness
from core.maven_db_guard import MavenDBAccessRestrictedError, resolve_maven_db_restriction
from services.feedback_conflict import deactivate_live_conflicts, find_conflicting
from services.vector_db import (
    count_feedback_instruction_points,
    count_feedback_sql_example_points,
    count_company_document_points,
    delete_feedback_instruction,
    delete_feedback_sql_example,
    get_feedback_instruction_collection_name,
    get_feedback_sql_example_collection_name,
    upsert_feedback_instruction,
    upsert_feedback_sql_example,
)
from utils.feedback_sql import deserialize_proposed_sql_entries, serialize_proposed_sql_entries


router = APIRouter(tags=["Admin Knowledge Health"])


def _utc_to_local(dt: Optional[datetime], offset_minutes: int) -> Optional[datetime]:
    if dt is None:
        return None
    return dt + timedelta(minutes=offset_minutes)


def _resolve_admin_scope_company_code(
    *,
    current_user: User,
    company_code: Optional[str],
) -> str:
    if not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required")

    requested = (company_code or "").strip() or None
    current_company = (current_user.company_id or "").strip() or None

    if current_user.is_superadmin():
        if requested:
            return requested
        if current_company:
            return current_company
        raise HTTPException(status_code=400, detail="company_code is required for superadmin scope")

    if requested and requested != current_company:
        raise HTTPException(status_code=403, detail="You can only access your own company scope")

    if not current_company:
        raise HTTPException(status_code=400, detail="Current admin user is not assigned to a company")
    return current_company


def _extract_context_source_count(
    config: CompanyConfig | None,
    onboarding: OrganizationOnboardingProfile | None,
) -> int:
    count = 0
    if onboarding and (onboarding.organization_description or "").strip():
        count += 1
    general_prompt = ((config.general_prompt or config.prompt) if config else None) or ""
    technical_prompt = (config.technical_prompt if config else None) or ""
    if general_prompt.strip():
        count += 1
    if technical_prompt.strip():
        count += 1
    return count


def _build_feedback_response_item(
    feedback: Feedback,
    *,
    connection_name: Optional[str],
    user_name: Optional[str],
    user_email: Optional[str],
    reviewed_by_name: Optional[str],
    assistant_response: Optional[str],
) -> AdminKnowledgeFeedbackItemResponse:
    improvement_type = classify_feedback_improvement_type(
        feedback_type=feedback.feedback_type,
        original_sql=feedback.original_sql,
        rule_text=feedback.rule_text,
        user_comment=feedback.user_comment,
    )
    if getattr(feedback, "is_migrated", 0):
        # Feedback.user_id is remapped to the importing admin during export/import
        # (services/export_import_service.py), so the resolved name/email there is
        # whoever ran the import, not the original submitter. Show a generic label
        # instead of misattributing the feedback to the importing admin.
        user_name = "Migrated"
        user_email = None
    return AdminKnowledgeFeedbackItemResponse(
        feedback_id=feedback.id,
        qdrant_point_id=feedback.qdrant_point_id,
        company_id=feedback.company_id,
        connection_id=feedback.connection_id,
        connection_name=connection_name,
        user_id=feedback.user_id,
        user_name=user_name,
        user_email=user_email,
        feedback_type=feedback.feedback_type,
        review_status=getattr(feedback, "review_status", "pending") or "pending",
        selected_for_context=bool(getattr(feedback, "is_active", 0)),
        improvement_type=improvement_type,
        priority=classify_feedback_priority(
            feedback_type=feedback.feedback_type,
            review_status=getattr(feedback, "review_status", "pending") or "pending",
            has_rule_text=bool(feedback.rule_text),
        ),
        user_comment=feedback.user_comment,
        original_query=feedback.original_query,
        original_sql=feedback.original_sql,
        proposed_sql=deserialize_proposed_sql_entries(getattr(feedback, "proposed_sql", None)),
        accepted_sql_index=getattr(feedback, "accepted_sql_index", None),
        regeneration_status=getattr(feedback, "regeneration_status", None),
        regeneration_error=getattr(feedback, "regeneration_error", None),
        regenerated_at=getattr(feedback, "regenerated_at", None),
        assistant_response=assistant_response,
        rule_text=feedback.rule_text,
        relevance_score=getattr(feedback, "relevance_score", None),
        review_notes=getattr(feedback, "review_notes", None),
        created_at=feedback.created_at,
        updated_at=feedback.updated_at,
        reviewed_at=getattr(feedback, "reviewed_at", None),
        reviewed_by_user_id=getattr(feedback, "reviewed_by_user_id", None),
        reviewed_by_name=reviewed_by_name,
        session_id=feedback.session_id,
        message_id=feedback.message_id,
    )


@router.get("/admin/knowledge-health/overview", response_model=AdminKnowledgeOverviewResponse)
async def get_admin_knowledge_health_overview(
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    scoped_company_code = _resolve_admin_scope_company_code(
        current_user=current_user,
        company_code=company_code,
    )

    member_count_result = await db.execute(
        select(func.count()).select_from(User).where(User.company_id == scoped_company_code)
    )
    feedback_enabled_result = await db.execute(
        select(func.count()).select_from(User).where(
            User.company_id == scoped_company_code,
            User.can_give_feedback == 1,
        )
    )

    feedback_rows_result = await db.execute(
        select(Feedback).where(Feedback.company_id == scoped_company_code)
    )
    feedback_rows = list(feedback_rows_result.scalars().all())
    negative_feedback_rows = [row for row in feedback_rows if row.feedback_type == "not_satisfied"]

    documents_result = await db.execute(
        select(CompanyConfigDocument).where(CompanyConfigDocument.company_code == scoped_company_code)
    )
    category_documents_result = await db.execute(
        select(WorkCategoryDocument).where(WorkCategoryDocument.company_code == scoped_company_code)
    )
    knowledge_documents = list(documents_result.scalars().all()) + list(category_documents_result.scalars().all())

    connections_result = await db.execute(
        select(Connection)
        .join(User, User.id == Connection.user_id)
        .where(
            User.company_id == scoped_company_code,
            Connection.is_deleted == 0,
        )
    )
    connections = list(connections_result.scalars().all())

    table_pref_result = await db.execute(
        select(ConnectionTablePreference).where(ConnectionTablePreference.company_code == scoped_company_code)
    )
    latest_table_pref_map: Dict[tuple[int, str], ConnectionTablePreference] = {}
    for row in table_pref_result.scalars().all():
        key = (int(row.connection_id), str(row.table_name))
        existing = latest_table_pref_map.get(key)
        if existing is None or (existing.updated_at or existing.created_at or datetime.min.replace(tzinfo=timezone.utc)) < (
            row.updated_at or row.created_at or datetime.min.replace(tzinfo=timezone.utc)
        ):
            latest_table_pref_map[key] = row

    available_table_count = sum(1 for row in latest_table_pref_map.values() if bool(row.is_available))
    selected_table_count = sum(
        1 for row in latest_table_pref_map.values()
        if bool(row.is_available) and bool(row.is_selected)
    )

    config_result = await db.execute(
        select(CompanyConfig).where(CompanyConfig.company_code == scoped_company_code)
    )
    onboarding_result = await db.execute(
        select(OrganizationOnboardingProfile).where(
            OrganizationOnboardingProfile.company_code == scoped_company_code
        )
    )
    config = config_result.scalar_one_or_none()
    onboarding = onboarding_result.scalar_one_or_none()

    # ── Qdrant source counts (what the AI can actually retrieve) ──
    qdrant_feedback_instruction_count = 0
    qdrant_feedback_sql_example_count = 0
    qdrant_company_document_count = 0
    qdrant_available = False
    connection_ids = [int(c.id) for c in connections if c.id]
    try:
        if connection_ids:
            fi_results, fse_results = await asyncio.gather(
                asyncio.gather(*[
                    asyncio.to_thread(count_feedback_instruction_points, scoped_company_code, cid)
                    for cid in connection_ids
                ]),
                asyncio.gather(*[
                    asyncio.to_thread(count_feedback_sql_example_points, scoped_company_code, cid)
                    for cid in connection_ids
                ]),
            )
            qdrant_feedback_instruction_count = sum(
                n for n in fi_results if isinstance(n, int)
            )
            qdrant_feedback_sql_example_count = sum(
                n for n in fse_results if isinstance(n, int)
            )
        doc = await asyncio.to_thread(count_company_document_points, scoped_company_code)
        qdrant_company_document_count = doc if isinstance(doc, int) else 0
        qdrant_available = True
    except Exception as exc:
        logger.warning("Qdrant count queries failed for %s: %s", scoped_company_code, exc)

    qdrant_feedback_total = qdrant_feedback_instruction_count + qdrant_feedback_sql_example_count

    # ── Live connection health pings ──
    connection_live_count = 0
    connection_restricted_count = 0
    if connections:
        ping_results = await asyncio.gather(
            *[asyncio.wait_for(check_connection_liveness(c), timeout=10.0) for c in connections],
            return_exceptions=True,
        )
        for result in ping_results:
            if result is True:
                connection_live_count += 1
            elif isinstance(result, MavenDBAccessRestrictedError) or (
                isinstance(result, BaseException)
                and resolve_maven_db_restriction(result) is not None
            ):
                connection_restricted_count += 1
            elif isinstance(result, BaseException):
                logger.debug(
                    "Admin knowledge liveness ping failed for company=%s: %s",
                    scoped_company_code,
                    type(result).__name__,
                )

    summary = {
        "member_count": int(member_count_result.scalar() or 0),
        "feedback_enabled_member_count": int(feedback_enabled_result.scalar() or 0),
        "total_feedback_count": len(feedback_rows),
        "negative_feedback_count": len(negative_feedback_rows),
        "pending_feedback_count": sum(1 for row in negative_feedback_rows if row.review_status == "pending"),
        "accepted_feedback_count": min(qdrant_feedback_total, len(negative_feedback_rows)),
        "declined_feedback_count": sum(1 for row in negative_feedback_rows if row.review_status == "declined"),
        "active_rule_count": min(qdrant_feedback_total, len(negative_feedback_rows)),
        "knowledge_file_count": len(knowledge_documents),
        "ready_knowledge_file_count": qdrant_company_document_count,
        "total_connection_count": len(connections),
        "active_connection_count": connection_live_count,
        "selected_table_count": selected_table_count,
        "available_table_count": available_table_count,
        "qdrant_available": qdrant_available,
        "qdrant_feedback_instruction_count": qdrant_feedback_instruction_count,
        "qdrant_feedback_sql_example_count": qdrant_feedback_sql_example_count,
        "qdrant_company_document_count": qdrant_company_document_count,
        "connection_live_count": connection_live_count,
    }
    summary_response = AdminKnowledgeSummaryResponse(**summary)
    context_source_count = _extract_context_source_count(config, onboarding)
    gauges = build_company_knowledge_gauges(summary_response, context_source_count=context_source_count)
    trend = build_trend_from_gauges(gauges)

    return AdminKnowledgeOverviewResponse(
        company_code=scoped_company_code,
        last_analyzed_at=datetime.now(timezone.utc),
        summary=summary_response,
        gauges=gauges,
        performance_over_time=trend,
    )


@router.get("/admin/knowledge-health/users", response_model=AdminKnowledgeUserListResponse)
async def get_admin_knowledge_health_users(
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    scoped_company_code = _resolve_admin_scope_company_code(
        current_user=current_user,
        company_code=company_code,
    )

    stmt = select(User).where(User.company_id == scoped_company_code)
    if not current_user.is_superadmin():
        stmt = stmt.where(
            or_(
                User.roles.is_(None),
                ~User.roles.like('%"superadmin"%'),
            )
        )
    if search:
        pattern = f"%{search}%"
        stmt = stmt.where(or_(User.name.ilike(pattern), User.email.ilike(pattern)))

    count_stmt = select(func.count()).select_from(stmt.subquery())
    total_result = await db.execute(count_stmt)
    total = int(total_result.scalar() or 0)

    result = await db.execute(
        stmt.order_by(User.created_at.desc()).offset((page - 1) * limit).limit(limit)
    )
    users = list(result.scalars().all())

    user_ids = [user.id for user in users]
    feedback_counts: Dict[int, dict] = {}
    if user_ids:
        feedback_result = await db.execute(
            select(Feedback).where(
                Feedback.company_id == scoped_company_code,
                Feedback.user_id.in_(user_ids),
            )
        )
        for feedback in feedback_result.scalars().all():
            bucket = feedback_counts.setdefault(
                int(feedback.user_id),
                {
                    "feedback_count": 0,
                    "negative_feedback_count": 0,
                    "pending_feedback_count": 0,
                    "accepted_feedback_count": 0,
                    "declined_feedback_count": 0,
                    "last_feedback_at": None,
                },
            )
            bucket["feedback_count"] += 1
            if feedback.feedback_type == "not_satisfied":
                bucket["negative_feedback_count"] += 1
                if feedback.review_status == "pending":
                    bucket["pending_feedback_count"] += 1
                elif feedback.review_status == "accepted":
                    bucket["accepted_feedback_count"] += 1
                elif feedback.review_status == "declined":
                    bucket["declined_feedback_count"] += 1
            if bucket["last_feedback_at"] is None or (
                feedback.created_at and feedback.created_at > bucket["last_feedback_at"]
            ):
                bucket["last_feedback_at"] = feedback.created_at

    items = [
        AdminKnowledgeUserListItemResponse(
            user_id=user.id,
            name=user.name or user.username,
            email=user.email or user.username,
            roles=user.get_roles(),
            status="active" if user.is_active == 1 else "inactive",
            can_give_feedback=bool(getattr(user, "can_give_feedback", 1)),
            **feedback_counts.get(
                int(user.id),
                {
                    "feedback_count": 0,
                    "negative_feedback_count": 0,
                    "pending_feedback_count": 0,
                    "accepted_feedback_count": 0,
                    "declined_feedback_count": 0,
                    "last_feedback_at": None,
                },
            ),
        )
        for user in users
    ]

    return AdminKnowledgeUserListResponse(
        members=items,
        total=total,
        page=page,
        pages=(total + limit - 1) // limit if total else 1,
    )


@router.get("/admin/knowledge-health/contributions", response_model=AdminContributionsResponse)
async def get_admin_knowledge_health_contributions(
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: Optional[str] = Query(None),
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    offset_minutes = int(getattr(request.state, "user_offset_minutes", 0) or 0)
    scoped_company_code = _resolve_admin_scope_company_code(
        current_user=current_user,
        company_code=company_code,
    )

    # ── Users (same as /users endpoint) ──────────────────────────────────
    user_stmt = select(User).where(User.company_id == scoped_company_code)
    if not current_user.is_superadmin():
        user_stmt = user_stmt.where(
            or_(
                User.roles.is_(None),
                ~User.roles.like('%"superadmin"%'),
            )
        )
    if search:
        pattern = f"%{search}%"
        user_stmt = user_stmt.where(or_(User.name.ilike(pattern), User.email.ilike(pattern)))

    count_stmt = select(func.count()).select_from(user_stmt.subquery())
    total_result = await db.execute(count_stmt)
    total_members = int(total_result.scalar() or 0)

    user_result = await db.execute(
        user_stmt.order_by(User.created_at.desc()).offset((page - 1) * limit).limit(limit)
    )
    users = list(user_result.scalars().all())

    user_ids = [u.id for u in users]
    user_feedback_counts: Dict[int, dict] = {}
    if user_ids:
        fb_result = await db.execute(
            select(Feedback).where(
                Feedback.company_id == scoped_company_code,
                Feedback.user_id.in_(user_ids),
            )
        )
        for feedback in fb_result.scalars().all():
            bucket = user_feedback_counts.setdefault(
                int(feedback.user_id),
                {
                    "feedback_count": 0,
                    "negative_feedback_count": 0,
                    "pending_feedback_count": 0,
                    "accepted_feedback_count": 0,
                    "declined_feedback_count": 0,
                    "last_feedback_at": None,
                },
            )
            bucket["feedback_count"] += 1
            if feedback.feedback_type == "not_satisfied":
                bucket["negative_feedback_count"] += 1
                if feedback.review_status == "pending":
                    bucket["pending_feedback_count"] += 1
                elif feedback.review_status == "accepted":
                    bucket["accepted_feedback_count"] += 1
                elif feedback.review_status == "declined":
                    bucket["declined_feedback_count"] += 1
            if bucket["last_feedback_at"] is None or (
                feedback.created_at and feedback.created_at > bucket["last_feedback_at"]
            ):
                bucket["last_feedback_at"] = feedback.created_at

    members = [
        ContributionUserItemResponse(
            user_id=user.id,
            name=user.name or user.username,
            email=user.email or user.username,
            roles=user.get_roles(),
            status="active" if user.is_active == 1 else "inactive",
            can_give_feedback=bool(getattr(user, "can_give_feedback", 1)),
            **user_feedback_counts.get(
                int(user.id),
                {
                    "feedback_count": 0,
                    "negative_feedback_count": 0,
                    "pending_feedback_count": 0,
                    "accepted_feedback_count": 0,
                    "declined_feedback_count": 0,
                    "last_feedback_at": None,
                },
            ),
        )
        for user in users
    ]

    # ── Feedbacks grouped by review_status ──────────────────────────────
    reviewer = aliased(User)
    all_feedback_stmt = (
        select(
            Feedback,
            User.name.label("user_name"),
            User.email.label("user_email"),
            Connection.connection_name.label("connection_name"),
            reviewer.name.label("reviewed_by_name"),
        )
        .join(User, User.id == Feedback.user_id)
        .outerjoin(Connection, Connection.id == Feedback.connection_id)
        .outerjoin(reviewer, reviewer.id == Feedback.reviewed_by_user_id)
        .where(
            Feedback.company_id == scoped_company_code,
            Feedback.feedback_type == "not_satisfied",
        )
    )

    all_result = await db.execute(
        all_feedback_stmt.order_by(Feedback.created_at.desc())
    )
    all_rows = all_result.all()

    message_ids = [row[0].message_id for row in all_rows if row[0].message_id]
    assistant_message_map: Dict[int, str] = {}
    if message_ids:
        messages_result = await db.execute(
            select(ChatMessage).where(ChatMessage.id.in_(message_ids))
        )
        assistant_message_map = {
            int(message.id): message.content
            for message in messages_result.scalars().all()
        }

    grouped: Dict[str, list] = {"accepted": [], "pending": [], "declined": []}
    for row in all_rows:
        fb = row[0]
        status = fb.review_status or "pending"
        if status not in grouped:
            continue
        grouped[status].append(
            _build_feedback_response_item(
                fb,
                connection_name=row.connection_name,
                user_name=row.user_name,
                user_email=row.user_email,
                reviewed_by_name=row.reviewed_by_name,
                assistant_response=assistant_message_map.get(int(fb.message_id or 0)),
            )
        )

    # ── Convert UTC timestamps to user local time ──────────────────────
    for member in members:
        member.last_feedback_at = _utc_to_local(member.last_feedback_at, offset_minutes)

    for status_key in ("accepted", "pending", "declined"):
        for item in grouped.get(status_key, []):
            item.created_at = _utc_to_local(item.created_at, offset_minutes)
            item.updated_at = _utc_to_local(item.updated_at, offset_minutes)
            item.reviewed_at = _utc_to_local(item.reviewed_at, offset_minutes)
            item.regenerated_at = _utc_to_local(item.regenerated_at, offset_minutes)

    accepted_feedbacks = grouped.get("accepted", [])
    pending_feedbacks = grouped.get("pending", [])
    declined_feedbacks = grouped.get("declined", [])

    return AdminContributionsResponse(
        members=members,
        total_members=total_members,
        feedbacks=ContributionFeedbackGroupResponse(
            accepted=accepted_feedbacks,
            pending=pending_feedbacks,
            declined=declined_feedbacks,
        ),
        feedback_summary=ContributionFeedbackSummaryResponse(
            total_accepted=len(accepted_feedbacks),
            total_pending=len(pending_feedbacks),
            total_declined=len(declined_feedbacks),
            total_feedback=len(all_rows),
        ),
    )


@router.get("/admin/knowledge-health/feedback", response_model=AdminKnowledgeFeedbackListResponse)
async def get_admin_knowledge_feedback(
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    review_status: Optional[str] = Query(None),
    feedback_type: Optional[str] = Query(None),
    connection_id: Optional[int] = Query(None),
    user_id: Optional[int] = Query(None),
    search: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    scoped_company_code = _resolve_admin_scope_company_code(
        current_user=current_user,
        company_code=company_code,
    )

    reviewer = aliased(User)
    stmt = (
        select(
            Feedback,
            User.name.label("user_name"),
            User.email.label("user_email"),
            Connection.connection_name.label("connection_name"),
            reviewer.name.label("reviewed_by_name"),
        )
        .join(User, User.id == Feedback.user_id)
        .outerjoin(Connection, Connection.id == Feedback.connection_id)
        .outerjoin(reviewer, reviewer.id == Feedback.reviewed_by_user_id)
        .where(Feedback.company_id == scoped_company_code)
    )

    if review_status:
        stmt = stmt.where(Feedback.review_status == review_status)
    if feedback_type:
        stmt = stmt.where(Feedback.feedback_type == feedback_type)
    if connection_id is not None:
        stmt = stmt.where(Feedback.connection_id == connection_id)
    if user_id is not None:
        stmt = stmt.where(Feedback.user_id == user_id)
    if search:
        pattern = f"%{search}%"
        stmt = stmt.where(
            or_(
                Feedback.user_comment.ilike(pattern),
                Feedback.original_query.ilike(pattern),
                Feedback.original_sql.ilike(pattern),
                Feedback.rule_text.ilike(pattern),
                User.name.ilike(pattern),
                User.email.ilike(pattern),
                Connection.connection_name.ilike(pattern),
            )
        )

    count_stmt = select(func.count()).select_from(stmt.subquery())
    count_result = await db.execute(count_stmt)
    total = int(count_result.scalar() or 0)

    result = await db.execute(
        stmt.order_by(
            case(
                (Feedback.review_status == "pending", 0),
                (Feedback.review_status == "accepted", 1),
                else_=2,
            ),
            Feedback.created_at.desc(),
        ).offset((page - 1) * limit).limit(limit)
    )
    rows = result.all()

    message_ids = [row[0].message_id for row in rows if row[0].message_id]
    assistant_message_map: Dict[int, str] = {}
    if message_ids:
        messages_result = await db.execute(
            select(ChatMessage).where(ChatMessage.id.in_(message_ids))
        )
        assistant_message_map = {
            int(message.id): message.content
            for message in messages_result.scalars().all()
        }

    items = [
        _build_feedback_response_item(
            row[0],
            connection_name=row.connection_name,
            user_name=row.user_name,
            user_email=row.user_email,
            reviewed_by_name=row.reviewed_by_name,
            assistant_response=assistant_message_map.get(int(row[0].message_id or 0)),
        )
        for row in rows
    ]

    return AdminKnowledgeFeedbackListResponse(
        items=items,
        total=total,
        page=page,
        pages=(total + limit - 1) // limit if total else 1,
    )


@router.get("/admin/knowledge-health/feedback/{feedback_id}", response_model=AdminKnowledgeFeedbackItemResponse)
async def get_admin_knowledge_feedback_detail(
    feedback_id: int,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    scoped_company_code = _resolve_admin_scope_company_code(
        current_user=current_user,
        company_code=company_code,
    )
    reviewer = aliased(User)
    result = await db.execute(
        select(
            Feedback,
            User.name.label("user_name"),
            User.email.label("user_email"),
            Connection.connection_name.label("connection_name"),
            reviewer.name.label("reviewed_by_name"),
        )
        .join(User, User.id == Feedback.user_id)
        .outerjoin(Connection, Connection.id == Feedback.connection_id)
        .outerjoin(reviewer, reviewer.id == Feedback.reviewed_by_user_id)
        .where(
            Feedback.id == feedback_id,
            Feedback.company_id == scoped_company_code,
        )
    )
    row = result.first()
    if row is None:
        raise HTTPException(status_code=404, detail="Feedback item not found")

    assistant_response = None
    if row[0].message_id:
        message_result = await db.execute(
            select(ChatMessage).where(ChatMessage.id == row[0].message_id)
        )
        message = message_result.scalar_one_or_none()
        assistant_response = getattr(message, "content", None)

    return _build_feedback_response_item(
        row[0],
        connection_name=row.connection_name,
        user_name=row.user_name,
        user_email=row.user_email,
        reviewed_by_name=row.reviewed_by_name,
        assistant_response=assistant_response,
    )


@router.patch("/admin/knowledge-health/feedback/{feedback_id}/review", response_model=AdminKnowledgeFeedbackItemResponse)
async def review_admin_knowledge_feedback(
    feedback_id: int,
    req_body: AdminKnowledgeReviewRequest,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    scoped_company_code = _resolve_admin_scope_company_code(
        current_user=current_user,
        company_code=company_code,
    )

    result = await db.execute(
        select(Feedback).where(
            Feedback.id == feedback_id,
            Feedback.company_id == scoped_company_code,
        )
    )
    feedback = result.scalar_one_or_none()
    if feedback is None:
        raise HTTPException(status_code=404, detail="Feedback item not found")

    if req_body.rule_text is not None:
        feedback.rule_text = req_body.rule_text

    if req_body.proposed_sql is not None:
        feedback.proposed_sql = serialize_proposed_sql_entries(req_body.proposed_sql)

    feedback.review_notes = req_body.review_notes
    feedback.reviewed_by_user_id = current_user.id
    feedback.reviewed_at = datetime.now(timezone.utc)

    # Resolve the chosen candidate when admin accepts. Required for not_satisfied
    # rows that have regenerated candidates: admin must pick one of them.
    chosen_candidate: Optional[Dict] = None
    candidates_now = deserialize_proposed_sql_entries(getattr(feedback, "proposed_sql", None)) or []
    edited_applied = False

    if req_body.decision == "accept":
        regen_status = getattr(feedback, "regeneration_status", None)
        if (
            feedback.feedback_type == "not_satisfied"
            and regen_status not in (None, "skipped", "done")
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Regeneration is still in progress for this feedback. "
                    "Wait for it to complete or run a manual regenerate."
                ),
            )
        if candidates_now:
            if req_body.selected_sql_index is None:
                raise HTTPException(
                    status_code=400,
                    detail="selected_sql_index is required when accepting a feedback row with regenerated candidates",
                )
            if req_body.selected_sql_index < 0 or req_body.selected_sql_index >= len(candidates_now):
                raise HTTPException(
                    status_code=400,
                    detail=f"selected_sql_index out of range (got {req_body.selected_sql_index}, have {len(candidates_now)} candidates)",
                )
            chosen_candidate = candidates_now[req_body.selected_sql_index]
            feedback.accepted_sql_index = req_body.selected_sql_index

            # Apply admin edit if provided. The edited SQL becomes the new
            # canonical SQL for that candidate slot AND the value pushed to
            # the per-company KB. Empty / whitespace-only edits are ignored.
            if req_body.edited_sql is not None:
                edited = req_body.edited_sql.strip()
                original = (chosen_candidate.get("sql") or "").strip()
                if edited and edited != original:
                    chosen_candidate["sql"] = edited
                    chosen_candidate["edited_by_admin"] = True
                    chosen_candidate["edited_at"] = datetime.now(timezone.utc).isoformat() + "Z"
                    candidates_now[req_body.selected_sql_index] = chosen_candidate
                    feedback.proposed_sql = serialize_proposed_sql_entries(candidates_now)
                    edited_applied = True
                    print(
                        f"[EDIT APPLIED] feedback_id={feedback.id} "
                        f"candidate_index={req_body.selected_sql_index} "
                        f"original_length={len(original)} edited_length={len(edited)} "
                        f"reviewed_by_user_id={current_user.id}",
                        flush=True,
                    )
                elif edited and edited == original:
                    print(
                        f"[EDIT NO-OP] feedback_id={feedback.id} "
                        f"candidate_index={req_body.selected_sql_index} "
                        f"(edited_sql == original — ignored)",
                        flush=True,
                    )
        feedback.review_status = "accepted"
        feedback.is_active = 1 if feedback.feedback_type == "not_satisfied" else 0
    else:
        feedback.review_status = "declined"
        feedback.is_active = 0
        feedback.accepted_sql_index = None

    await db.commit()
    await db.refresh(feedback)

    # ── Qdrant sync — single-step approval per REGEN_PLAN.md §1 ─────────────
    # Accept: upsert chosen SQL into knowledge_base_{company_code} as doc_type='feedback_rule'.
    # Decline: delete the point if it exists (idempotent).
    try:
        if req_body.decision == "accept" and bool(feedback.is_active):
            chosen_sql = (chosen_candidate or {}).get("sql") if isinstance(chosen_candidate, dict) else None
            chosen_rationale = (chosen_candidate or {}).get("rationale") if isinstance(chosen_candidate, dict) else None
            chosen_strategy = (chosen_candidate or {}).get("strategy") if isinstance(chosen_candidate, dict) else None
            chosen_confidence = (chosen_candidate or {}).get("confidence") if isinstance(chosen_candidate, dict) else None
            if not chosen_sql:
                # No regenerated candidate (e.g. legacy row, skipped regen) — fall back to original_sql.
                chosen_sql = feedback.original_sql or ""
            _approved_at = datetime.now(timezone.utc).isoformat() + "Z"
            sql_preview   = (chosen_sql or "").replace("\n", " ")[:120]
            rule_preview  = (feedback.rule_text or "").strip()[:100]
            q_preview     = (feedback.original_query or "").strip()[:100]
            print(
                f"[FEEDBACK->KB] ACCEPT feedback_id={feedback.id} "
                f"company={scoped_company_code} connection_id={feedback.connection_id} "
                f"point_id={feedback.qdrant_point_id} "
                f"reviewed_by_user_id={current_user.id} edited_by_admin={edited_applied} "
                f"has_rule_text={bool(rule_preview)} has_sql={bool(chosen_sql and chosen_sql.strip())} "
                f"strategy={chosen_strategy!r} confidence={chosen_confidence}",
                flush=True,
            )
            logger.info(
                "[FEEDBACK->KB] ACCEPT feedback_id=%s company=%s connection_id=%s "
                "point_id=%s reviewed_by=%s has_rule=%s has_sql=%s strategy=%s confidence=%s",
                feedback.id, scoped_company_code, feedback.connection_id,
                feedback.qdrant_point_id, current_user.id,
                bool(rule_preview), bool(chosen_sql and chosen_sql.strip()),
                chosen_strategy, chosen_confidence,
            )
            instruction_extra = {
                "sourceagent": "feedback_queue",
                "feedback_id": feedback.id,
                "approved_by_user_id": current_user.id,
                "approved_at": _approved_at,
                "session_id": feedback.session_id,
                "message_id": feedback.message_id,
            }
            sql_extra = {
                "sourceagent": "feedback_queue",
                "feedback_id": feedback.id,
                "approved_by_user_id": current_user.id,
                "approved_at": _approved_at,
                "original_sql": feedback.original_sql,
                "user_comment": feedback.user_comment,
                "session_id": feedback.session_id,
                "message_id": feedback.message_id,
            }
            _wrote_instruction = False
            _wrote_sql_example = False
            if feedback.rule_text and feedback.rule_text.strip():
                await upsert_feedback_instruction(
                    company_code=scoped_company_code,
                    connection_id=feedback.connection_id,
                    rule_id=feedback.qdrant_point_id,
                    rule_text=feedback.rule_text,
                    source_question=feedback.original_query or "",
                    extra_payload=instruction_extra,
                )
                _wrote_instruction = True
                _instr_col_name = get_feedback_instruction_collection_name(scoped_company_code, feedback.connection_id)
                print(
                    f"[FEEDBACK->KB] INSTRUCTION WRITTEN "
                    f"collection={_instr_col_name} "
                    f"feedback_id={feedback.id} approved_by={current_user.id} "
                    f"rule_text={rule_preview!r} source_question={q_preview!r}",
                    flush=True,
                )
                logger.info(
                    "[FEEDBACK->KB] INSTRUCTION WRITTEN collection=%s "
                    "feedback_id=%s approved_by=%s rule_text=%r source_question=%r",
                    _instr_col_name, feedback.id, current_user.id,
                    rule_preview, q_preview,
                )
            if chosen_sql and chosen_sql.strip():
                await upsert_feedback_sql_example(
                    company_code=scoped_company_code,
                    connection_id=feedback.connection_id,
                    rule_id=feedback.qdrant_point_id,
                    user_question=feedback.original_query or "",
                    approved_sql=chosen_sql,
                    rationale=chosen_rationale or "",
                    strategy=chosen_strategy or "",
                    confidence=chosen_confidence,
                    extra_payload=sql_extra,
                )
                _wrote_sql_example = True
                _sql_col_name = get_feedback_sql_example_collection_name(scoped_company_code, feedback.connection_id)
                print(
                    f"[FEEDBACK->KB] SQL EXAMPLE WRITTEN "
                    f"collection={_sql_col_name} "
                    f"feedback_id={feedback.id} approved_by={current_user.id} "
                    f"user_question={q_preview!r} strategy={chosen_strategy!r} "
                    f"confidence={chosen_confidence} sql_preview={sql_preview!r}",
                    flush=True,
                )
                logger.info(
                    "[FEEDBACK->KB] SQL EXAMPLE WRITTEN collection=%s "
                    "feedback_id=%s approved_by=%s user_question=%r strategy=%s confidence=%s",
                    _sql_col_name, feedback.id, current_user.id,
                    q_preview, chosen_strategy, chosen_confidence,
                )
                await dispatch_feedback_graph_update(
                    feedback_id=feedback.id,
                    company_code=scoped_company_code,
                    connection_id=feedback.connection_id,
                    approved_sql=chosen_sql,
                    rule_text=feedback.rule_text or "",
                    approved_by_user_id=current_user.id,
                )
            if not _wrote_instruction and not _wrote_sql_example:
                print(
                    f"[FEEDBACK->KB] NOTHING WRITTEN feedback_id={feedback.id} "
                    f"(rule_text empty and no sql) — check feedback row",
                    flush=True,
                )
                logger.warning(
                    "[FEEDBACK->KB] NOTHING WRITTEN feedback_id=%s — rule_text and chosen_sql both empty",
                    feedback.id,
                )
            else:
                print(
                    f"[FEEDBACK->KB] OK feedback_id={feedback.id} "
                    f"wrote={'instruction+sql' if (_wrote_instruction and _wrote_sql_example) else 'instruction' if _wrote_instruction else 'sql_example'}",
                    flush=True,
                )
                try:
                    conflicts = await find_conflicting(
                        db,
                        query=feedback.original_query or "",
                        new_rule=feedback.rule_text or "",
                        company_code=scoped_company_code,
                        connection_id=feedback.connection_id,
                        exclude_id=feedback.id,
                    )
                    deactivated = await deactivate_live_conflicts(
                        db,
                        winner=feedback,
                        company_code=scoped_company_code,
                        conflicts=conflicts,
                    )
                    if deactivated:
                        await db.commit()
                        print(
                            f"[FEEDBACK->KB] SUPERSEDED {deactivated} by feedback_id={feedback.id}",
                            flush=True,
                        )
                except Exception as supersede_exc:  # noqa: BLE001
                    logger.warning(
                        "[FEEDBACK->KB] SUPERSEDE FAILED feedback_id=%s error=%s",
                        feedback.id, supersede_exc,
                    )
        else:
            # Decline / inactive — remove from KB if previously upserted.
            _decline_rule_preview = (feedback.rule_text or "").strip()[:100]
            _decline_q_preview    = (feedback.original_query or "").strip()[:100]
            print(
                f"[FEEDBACK->KB] DECLINE feedback_id={feedback.id} "
                f"company={scoped_company_code} connection_id={feedback.connection_id} "
                f"point_id={feedback.qdrant_point_id} reviewed_by_user_id={current_user.id} "
                f"rule_text={_decline_rule_preview!r} original_query={_decline_q_preview!r}",
                flush=True,
            )
            logger.info(
                "[FEEDBACK->KB] DECLINE feedback_id=%s company=%s connection_id=%s "
                "point_id=%s reviewed_by=%s rule_text=%r original_query=%r",
                feedback.id, scoped_company_code, feedback.connection_id,
                feedback.qdrant_point_id, current_user.id,
                _decline_rule_preview, _decline_q_preview,
            )
            try:
                di = await delete_feedback_instruction(
                    scoped_company_code, feedback.connection_id, feedback.qdrant_point_id,
                )
                ds = await delete_feedback_sql_example(
                    scoped_company_code, feedback.connection_id, feedback.qdrant_point_id,
                )
                _instr_col_name = get_feedback_instruction_collection_name(scoped_company_code, feedback.connection_id)
                _sql_col_name = get_feedback_sql_example_collection_name(scoped_company_code, feedback.connection_id)
                print(
                    f"[FEEDBACK->KB] DECLINE OK feedback_id={feedback.id} "
                    f"instruction={'DELETED' if di else 'NO-OP (not found)'} "
                    f"sql_example={'DELETED' if ds else 'NO-OP (not found)'} "
                    f"collections={_instr_col_name}+{_sql_col_name}",
                    flush=True,
                )
                logger.info(
                    "[FEEDBACK->KB] DECLINE OK feedback_id=%s instruction=%s sql_example=%s",
                    feedback.id,
                    "DELETED" if di else "NO-OP",
                    "DELETED" if ds else "NO-OP",
                )
                await dispatch_feedback_graph_update(
                    feedback_id=feedback.id,
                    company_code=scoped_company_code,
                    connection_id=feedback.connection_id,
                    approved_by_user_id=current_user.id,
                    operation="deactivate",
                )
            except Exception as exc:
                print(
                    f"[FEEDBACK->KB] DECLINE DELETE FAILED feedback_id={feedback.id} error={exc!r} "
                    f"(swallowed — MySQL state is authoritative)",
                    flush=True,
                )
                logger.warning(
                    "[FEEDBACK->KB] DECLINE DELETE FAILED feedback_id=%s error=%s",
                    feedback.id, exc,
                )
    except HTTPException:
        raise
    except Exception as exc:
        print(
            f"[FEEDBACK->KB] FAILED feedback_id={feedback.id} error={exc!r}",
            flush=True,
        )
        logger.error(
            "[FEEDBACK->KB] FAILED feedback_id=%s error=%s",
            feedback.id, exc,
        )
        raise HTTPException(status_code=500, detail=f"Failed to sync feedback state to KB: {str(exc)}")

    try:
        logger.info(
            "[FEEDBACK SUMMARY] review trigger feedback_id=%s decision=%s "
            "review_status=%s is_active=%s company=%s connection_id=%s",
            feedback.id, req_body.decision, feedback.review_status,
            feedback.is_active, scoped_company_code, feedback.connection_id,
        )
        await dispatch_feedback_summary_rebuild(
            scoped_company_code, feedback.connection_id,
        )
    except Exception as summary_exc:  # noqa: BLE001
        logger.warning(
            "[FEEDBACK SUMMARY] dispatch failed feedback_id=%s company=%s connection_id=%s error=%s",
            feedback.id, scoped_company_code, feedback.connection_id, summary_exc,
        )

    connection_result = await db.execute(
        select(Connection).where(Connection.id == feedback.connection_id)
    )
    owner_result = await db.execute(
        select(User).where(User.id == feedback.user_id)
    )
    connection = connection_result.scalar_one_or_none()
    owner = owner_result.scalar_one_or_none()
    assistant_response = None
    if feedback.message_id:
        message_result = await db.execute(
            select(ChatMessage).where(ChatMessage.id == feedback.message_id)
        )
        message = message_result.scalar_one_or_none()
        assistant_response = getattr(message, "content", None)

    return _build_feedback_response_item(
        feedback,
        connection_name=getattr(connection, "connection_name", None),
        user_name=getattr(owner, "name", None),
        user_email=getattr(owner, "email", None),
        reviewed_by_name=current_user.name or current_user.username,
        assistant_response=assistant_response,
    )


@router.post(
    "/admin/knowledge-health/feedback/{feedback_id}/regenerate",
    response_model=AdminKnowledgeFeedbackItemResponse,
)
async def regenerate_admin_knowledge_feedback(
    feedback_id: int,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Manually re-run the feedback regeneration job.

    Allowed in any state. If the row was previously approved, the corresponding
    KB point is removed and approval columns are reset before redispatching.
    No retry cap, no auto-retry — admin retries via this endpoint.
    """
    scoped_company_code = _resolve_admin_scope_company_code(
        current_user=current_user,
        company_code=company_code,
    )

    result = await db.execute(
        select(Feedback).where(
            Feedback.id == feedback_id,
            Feedback.company_id == scoped_company_code,
        )
    )
    feedback = result.scalar_one_or_none()
    if feedback is None:
        raise HTTPException(status_code=404, detail="Feedback item not found")

    was_accepted = feedback.review_status == "accepted"
    feedback.proposed_sql = None
    feedback.accepted_sql_index = None
    feedback.regeneration_status = "pending"
    feedback.regeneration_error = None
    feedback.regenerated_at = None

    if was_accepted:
        # Roll the row back to pending and remove its KB point so future chat
        # queries do not retrieve a stale rule while regeneration runs.
        feedback.review_status = "pending"
        feedback.is_active = 0
        feedback.reviewed_by_user_id = None
        feedback.reviewed_at = None
        _regen_rule_preview = (feedback.rule_text or "").strip()[:100]
        _regen_q_preview    = (feedback.original_query or "").strip()[:100]
        print(
            f"[FEEDBACK->KB] REGEN ROLLBACK feedback_id={feedback.id} "
            f"company={scoped_company_code} connection_id={feedback.connection_id} "
            f"point_id={feedback.qdrant_point_id} triggered_by_user_id={current_user.id} "
            f"rule_text={_regen_rule_preview!r} original_query={_regen_q_preview!r}",
            flush=True,
        )
        logger.info(
            "[FEEDBACK->KB] REGEN ROLLBACK feedback_id=%s company=%s connection_id=%s "
            "point_id=%s triggered_by=%s rule_text=%r original_query=%r",
            feedback.id, scoped_company_code, feedback.connection_id,
            feedback.qdrant_point_id, current_user.id,
            _regen_rule_preview, _regen_q_preview,
        )
        try:
            di = await delete_feedback_instruction(
                scoped_company_code, feedback.connection_id, feedback.qdrant_point_id,
            )
            ds = await delete_feedback_sql_example(
                scoped_company_code, feedback.connection_id, feedback.qdrant_point_id,
            )
            await dispatch_feedback_graph_update(
                feedback_id=feedback.id,
                company_code=scoped_company_code,
                connection_id=feedback.connection_id,
                approved_by_user_id=current_user.id,
                operation="deactivate",
            )
            _instr_col_name = get_feedback_instruction_collection_name(scoped_company_code, feedback.connection_id)
            _sql_col_name = get_feedback_sql_example_collection_name(scoped_company_code, feedback.connection_id)
            print(
                f"[FEEDBACK->KB] REGEN ROLLBACK OK feedback_id={feedback.id} "
                f"instruction={'DELETED' if di else 'NO-OP (not found)'} "
                f"sql_example={'DELETED' if ds else 'NO-OP (not found)'} "
                f"collections={_instr_col_name}+{_sql_col_name}",
                flush=True,
            )
            logger.info(
                "[FEEDBACK->KB] REGEN ROLLBACK OK feedback_id=%s instruction=%s sql_example=%s",
                feedback.id,
                "DELETED" if di else "NO-OP",
                "DELETED" if ds else "NO-OP",
            )
        except Exception as exc:
            print(
                f"[FEEDBACK->KB] REGEN ROLLBACK DELETE FAILED feedback_id={feedback.id} error={exc!r}",
                flush=True,
            )
            logger.warning(
                "[FEEDBACK->KB] REGEN ROLLBACK DELETE FAILED feedback_id=%s error=%s",
                feedback.id, exc,
            )
        try:
            logger.info(
                "[FEEDBACK SUMMARY] regen rollback trigger feedback_id=%s company=%s connection_id=%s",
                feedback.id, scoped_company_code, feedback.connection_id,
            )
            await dispatch_feedback_summary_rebuild(
                scoped_company_code, feedback.connection_id,
            )
        except Exception as summary_exc:  # noqa: BLE001
            logger.warning(
                "[FEEDBACK SUMMARY] dispatch failed after regen rollback feedback_id=%s error=%s",
                feedback.id, summary_exc,
            )

    await db.commit()
    await db.refresh(feedback)

    try:
        await dispatch_feedback_regenerate(feedback.id)
        print(
            f"[REGEN DISPATCHED] feedback_id={feedback.id} "
            f"company={scoped_company_code} connection_id={feedback.connection_id} "
            f"triggered_by_user_id={current_user.id}",
            flush=True,
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"Failed to dispatch regeneration: {exc}")

    connection = (
        await db.execute(select(Connection).where(Connection.id == feedback.connection_id))
    ).scalar_one_or_none()
    owner = (
        await db.execute(select(User).where(User.id == feedback.user_id))
    ).scalar_one_or_none()
    assistant_response = None
    if feedback.message_id:
        message = (
            await db.execute(select(ChatMessage).where(ChatMessage.id == feedback.message_id))
        ).scalar_one_or_none()
        assistant_response = getattr(message, "content", None)

    return _build_feedback_response_item(
        feedback,
        connection_name=getattr(connection, "connection_name", None),
        user_name=getattr(owner, "name", None),
        user_email=getattr(owner, "email", None),
        reviewed_by_name=getattr(owner, "name", None),
        assistant_response=assistant_response,
    )


async def _load_admin_feedback_summary_response(
    db: AsyncSession,
    *,
    scoped_company_code: str,
    connection_id: int,
) -> AdminFeedbackConnectionSummaryResponse:
    connection = (
        await db.execute(
            select(Connection)
            .join(User, User.id == Connection.user_id)
            .where(
                Connection.id == connection_id,
                Connection.is_deleted == 0,
                User.company_id == scoped_company_code,
            )
        )
    ).scalar_one_or_none()
    if connection is None:
        raise HTTPException(status_code=404, detail="Connection not found")

    payload = await get_connection_feedback_summary_admin(
        db, scoped_company_code, connection_id,
    )
    # updated_at may already be an ISO string from the service helper
    updated_at = payload.get("updated_at")
    if isinstance(updated_at, str) and updated_at:
        try:
            updated_at = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
        except ValueError:
            updated_at = None

    return AdminFeedbackConnectionSummaryResponse(
        company_code=payload["company_code"],
        connection_id=payload["connection_id"],
        connection_name=getattr(connection, "connection_name", None),
        status=payload["status"],
        feedback_count=payload["feedback_count"],
        feedback_ids=payload["feedback_ids"],
        summary_text=payload["summary_text"],
        updated_at=updated_at,
        error=payload["error"],
    )


@router.get(
    "/admin/knowledge-health/connections/{connection_id}/feedback-summary",
    response_model=AdminFeedbackConnectionSummaryResponse,
)
async def get_admin_feedback_connection_summary(
    connection_id: int,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Read-only connection-level summary of all live accepted feedback rules."""
    scoped_company_code = _resolve_admin_scope_company_code(
        current_user=current_user,
        company_code=company_code,
    )
    return await _load_admin_feedback_summary_response(
        db,
        scoped_company_code=scoped_company_code,
        connection_id=connection_id,
    )


@router.post(
    "/admin/knowledge-health/connections/{connection_id}/feedback-summary/rebuild",
    response_model=AdminFeedbackConnectionSummaryRebuildResponse,
)
async def rebuild_admin_feedback_connection_summary(
    connection_id: int,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Enqueue a full rebuild of the connection feedback summary from live rules."""
    scoped_company_code = _resolve_admin_scope_company_code(
        current_user=current_user,
        company_code=company_code,
    )
    # Validate connection exists before enqueue
    summary = await _load_admin_feedback_summary_response(
        db,
        scoped_company_code=scoped_company_code,
        connection_id=connection_id,
    )
    try:
        dispatch_result = await dispatch_feedback_summary_rebuild(
            scoped_company_code, connection_id,
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"Failed to dispatch summary rebuild: {exc}") from exc

    logger.info(
        "[FEEDBACK SUMMARY] admin rebuild connection_id=%s company=%s "
        "by_user_id=%s result=%s",
        connection_id,
        scoped_company_code,
        current_user.id,
        dispatch_result,
    )
    return AdminFeedbackConnectionSummaryRebuildResponse(
        company_code=scoped_company_code,
        connection_id=connection_id,
        dispatch_status=str(dispatch_result.get("status") or "unknown"),
        summary=summary,
    )
