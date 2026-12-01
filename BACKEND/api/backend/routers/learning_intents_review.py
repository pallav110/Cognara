"""Admin review for proposed text instructions and structured metric definitions."""
from __future__ import annotations

import logging
import json
from datetime import datetime, timezone
from typing import Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

logger = logging.getLogger(__name__)

from config.database import get_db
from core.dependencies import get_current_user
from models import Connection, LearningIntent, User
from schemas import (
    LearningIntentItemResponse,
    LearningIntentListResponse,
    LearningIntentReviewRequest,
)
from services.vector_db import delete_feedback_instruction, upsert_feedback_instruction
from services.job_dispatcher import dispatch_drain_vector_outbox
from knowledge_base.governance.runtime_metric_service import (
    RuntimeMetricProposalError,
    parse_metric_proposal,
    promote_metric_learning_intent,
    remove_metric_learning_intent,
)


router = APIRouter(tags=["Learning Intents Review"])


def _metric_proposal(row: LearningIntent) -> Optional[Dict]:
    if row.learning_type != "metric_definition" or not row.proposal_json:
        return None
    try:
        parsed = json.loads(row.proposal_json)
        return parsed if isinstance(parsed, dict) else None
    except (TypeError, json.JSONDecodeError):
        return None


async def _dispatch_vector_outbox_best_effort() -> None:
    try:
        await dispatch_drain_vector_outbox(batch_size=50)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[LEARNING->KB] vector outbox dispatch failed; scheduled drain will retry: %s",
            exc,
        )


def _resolve_admin_scope_company_code(
    *,
    current_user: User,
    company_code: Optional[str],
) -> str:
    """Resolve and authorize the company scope for an admin request."""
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


def _build_item_response(
    row: LearningIntent,
    *,
    connection_name: Optional[str],
    user_name: Optional[str],
    user_email: Optional[str],
    reviewed_by_name: Optional[str],
) -> LearningIntentItemResponse:
    return LearningIntentItemResponse(
        id=row.id,
        company_id=row.company_id,
        connection_id=row.connection_id,
        connection_name=connection_name,
        user_id=row.user_id,
        user_name=user_name,
        user_email=user_email,
        session_id=row.session_id,
        message_id=row.message_id,
        original_query=row.original_query,
        learning_type=row.learning_type,
        extracted_rule=row.extracted_rule,
        metric_proposal=_metric_proposal(row),
        applied_record_key=row.applied_record_key,
        status=row.status,
        instruction_point_id=row.instruction_point_id,
        review_notes=row.review_notes,
        reviewed_by_user_id=row.reviewed_by_user_id,
        reviewed_by_name=reviewed_by_name,
        reviewed_at=row.reviewed_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


@router.get("/admin/learning-intents", response_model=LearningIntentListResponse)
async def list_learning_intents(
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    status: Optional[str] = Query(None, description="Filter by status: pending | approved | rejected"),
    connection_id: Optional[int] = Query(None),
    user_id: Optional[int] = Query(None),
    learning_type: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List captured learning intents for admin review (queue view)."""
    scoped_company_code = _resolve_admin_scope_company_code(
        current_user=current_user,
        company_code=company_code,
    )

    reviewer = aliased(User)
    stmt = (
        select(
            LearningIntent,
            User.name.label("user_name"),
            User.email.label("user_email"),
            Connection.connection_name.label("connection_name"),
            reviewer.name.label("reviewed_by_name"),
        )
        .join(User, User.id == LearningIntent.user_id)
        .outerjoin(Connection, Connection.id == LearningIntent.connection_id)
        .outerjoin(reviewer, reviewer.id == LearningIntent.reviewed_by_user_id)
        .where(LearningIntent.company_id == scoped_company_code)
    )

    if status:
        stmt = stmt.where(LearningIntent.status == status)
    if connection_id is not None:
        stmt = stmt.where(LearningIntent.connection_id == connection_id)
    if user_id is not None:
        stmt = stmt.where(LearningIntent.user_id == user_id)
    if learning_type:
        stmt = stmt.where(LearningIntent.learning_type == learning_type)
    if search:
        pattern = f"%{search}%"
        stmt = stmt.where(
            or_(
                LearningIntent.original_query.ilike(pattern),
                LearningIntent.extracted_rule.ilike(pattern),
                User.name.ilike(pattern),
                User.email.ilike(pattern),
            )
        )

    count_stmt = select(func.count()).select_from(stmt.subquery())
    total = int((await db.execute(count_stmt)).scalar() or 0)

    result = await db.execute(
        stmt.order_by(
            case(
                (LearningIntent.status == "pending", 0),
                (LearningIntent.status == "approved", 1),
                else_=2,
            ),
            LearningIntent.created_at.desc(),
        )
        .offset((page - 1) * limit)
        .limit(limit)
    )
    rows = result.all()

    items = [
        _build_item_response(
            row[0],
            connection_name=row.connection_name,
            user_name=row.user_name,
            user_email=row.user_email,
            reviewed_by_name=row.reviewed_by_name,
        )
        for row in rows
    ]

    return LearningIntentListResponse(
        items=items,
        total=total,
        page=page,
        pages=(total + limit - 1) // limit if total else 1,
    )


async def _load_with_joins(
    db: AsyncSession,
    *,
    learning_intent_id: int,
    scoped_company_code: str,
):
    reviewer = aliased(User)
    result = await db.execute(
        select(
            LearningIntent,
            User.name.label("user_name"),
            User.email.label("user_email"),
            Connection.connection_name.label("connection_name"),
            reviewer.name.label("reviewed_by_name"),
        )
        .join(User, User.id == LearningIntent.user_id)
        .outerjoin(Connection, Connection.id == LearningIntent.connection_id)
        .outerjoin(reviewer, reviewer.id == LearningIntent.reviewed_by_user_id)
        .where(
            LearningIntent.id == learning_intent_id,
            LearningIntent.company_id == scoped_company_code,
        )
    )
    return result.first()


@router.get("/admin/learning-intents/{learning_intent_id}", response_model=LearningIntentItemResponse)
async def get_learning_intent(
    learning_intent_id: int,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    scoped_company_code = _resolve_admin_scope_company_code(
        current_user=current_user,
        company_code=company_code,
    )
    row = await _load_with_joins(
        db, learning_intent_id=learning_intent_id, scoped_company_code=scoped_company_code,
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Learning intent not found")

    return _build_item_response(
        row[0],
        connection_name=row.connection_name,
        user_name=row.user_name,
        user_email=row.user_email,
        reviewed_by_name=row.reviewed_by_name,
    )


@router.patch("/admin/learning-intents/{learning_intent_id}/review", response_model=LearningIntentItemResponse)
async def review_learning_intent(
    learning_intent_id: int,
    req_body: LearningIntentReviewRequest,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Approve (optionally edit) or reject a captured learning intent.

    Text rules are pushed into feedback instructions. Structured metric proposals
    are promoted to current governed metric rows and indexed through the vector outbox.
    """
    scoped_company_code = _resolve_admin_scope_company_code(
        current_user=current_user,
        company_code=company_code,
    )

    result = await db.execute(
        select(LearningIntent).where(
            LearningIntent.id == learning_intent_id,
            LearningIntent.company_id == scoped_company_code,
        )
    )
    row = result.scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Learning intent not found")

    logger.info(
        "[learning_intents_review] start id=%s decision=%s reviewer=%s company=%s "
        "status=%s type=%s rule=%r",
        learning_intent_id, req_body.decision, current_user.id, scoped_company_code,
        row.status, row.learning_type, (row.extracted_rule or "")[:120],
    )

    if req_body.extracted_rule is not None:
        edited = req_body.extracted_rule.strip()
        if edited:
            row.extracted_rule = edited

    if req_body.learning_type is not None:
        row.learning_type = req_body.learning_type.strip() or "none"

    if req_body.metric_proposal is not None:
        try:
            row.proposal_json = json.dumps(
                parse_metric_proposal(req_body.metric_proposal),
                sort_keys=True,
            )
        except RuntimeMetricProposalError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    if req_body.review_notes is not None:
        row.review_notes = req_body.review_notes

    row.reviewed_by_user_id = current_user.id
    row.reviewed_at = datetime.now(timezone.utc)

    if req_body.decision == "accept":
        if not (row.extracted_rule or "").strip():
            raise HTTPException(
                status_code=400,
                detail="Cannot approve a learning intent with an empty rule. Provide extracted_rule.",
            )
        if row.learning_type == "metric_definition":
            try:
                promotion = await promote_metric_learning_intent(
                    db,
                    learning_intent=row,
                    actor_id=current_user.id,
                )
                row.status = "approved"
                await db.commit()
                await db.refresh(row)
                await _dispatch_vector_outbox_best_effort()
                logger.info(
                    "[LEARNING->KB] METRIC PROMOTED learning_intent_id=%s record_key=%s version=%s outbox=%s",
                    row.id, promotion.record_key, promotion.version, promotion.outbox_count,
                )
            except RuntimeMetricProposalError as exc:
                await db.rollback()
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except Exception as exc:  # noqa: BLE001
                await db.rollback()
                logger.exception(
                    "[LEARNING->KB] metric promotion failed learning_intent_id=%s: %s",
                    row.id, exc,
                )
                raise HTTPException(
                    status_code=500,
                    detail="Metric approval could not be promoted. No metric was published.",
                ) from exc
        else:
            row.status = "approved"
            await db.commit()
            await db.refresh(row)

            try:
                approved_at = datetime.now(timezone.utc).isoformat() + "Z"
                await upsert_feedback_instruction(
                    company_code=scoped_company_code,
                    connection_id=row.connection_id,
                    rule_id=row.instruction_point_id,
                    rule_text=row.extracted_rule,
                    source_question=row.original_query or "",
                    extra_payload={
                        "sourceagent": "learning_queue",
                        "learning_intent_id": row.id,
                        "learning_type": row.learning_type,
                        "approved_by_user_id": current_user.id,
                        "approved_at": approved_at,
                        "session_id": row.session_id,
                        "message_id": row.message_id,
                    },
                )
                logger.info(
                    "[LEARNING->KB] INSTRUCTION WRITTEN collection=feedback_instruction_%s "
                    "learning_intent_id=%s approved_by=%s type=%s rule=%r",
                    scoped_company_code, row.id, current_user.id, row.learning_type,
                    (row.extracted_rule or "")[:120],
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception(
                    "[LEARNING->KB] upsert_feedback_instruction failed learning_intent_id=%s: %s",
                    row.id, exc,
                )
                raise HTTPException(
                    status_code=500,
                    detail="Approved in DB but failed to write the rule to the knowledge base. Please retry.",
                )
    else:
        row.status = "rejected"
        await db.commit()
        await db.refresh(row)

        if row.learning_type != "metric_definition":
            try:
                await delete_feedback_instruction(
                    scoped_company_code, row.connection_id, row.instruction_point_id,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "[LEARNING->KB] delete_feedback_instruction failed learning_intent_id=%s: %s",
                    row.id, exc,
                )

        logger.info(
            "[LEARNING] REJECTED learning_intent_id=%s by user=%s company=%s",
            row.id, current_user.id, scoped_company_code,
        )

    detail = await _load_with_joins(
        db, learning_intent_id=row.id, scoped_company_code=scoped_company_code,
    )
    if detail is None:
        return _build_item_response(
            row, connection_name=None, user_name=None, user_email=None, reviewed_by_name=None,
        )
    return _build_item_response(
        detail[0],
        connection_name=detail.connection_name,
        user_name=detail.user_name,
        user_email=detail.user_email,
        reviewed_by_name=detail.reviewed_by_name,
    )


@router.delete("/admin/learning-intents/{learning_intent_id}", response_model=LearningIntentItemResponse)
async def remove_learning_intent(
    learning_intent_id: int,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Remove an active (approved) learning rule.

    Deletes the rule from the Qdrant knowledge base and marks the MySQL row as
    'removed' so it no longer affects future queries. Only approved rules can be
    removed — pending/rejected rows have nothing in Qdrant to delete.
    """
    scoped_company_code = _resolve_admin_scope_company_code(
        current_user=current_user,
        company_code=company_code,
    )

    result = await db.execute(
        select(LearningIntent).where(
            LearningIntent.id == learning_intent_id,
            LearningIntent.company_id == scoped_company_code,
        )
    )
    row = result.scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Learning intent not found")

    if row.status != "approved":
        raise HTTPException(
            status_code=400,
            detail=f"Only approved rules can be removed (current status: {row.status})",
        )

    logger.info(
        "[learning_intents_review] remove id=%s company=%s rule=%r removed_by=%s",
        learning_intent_id, scoped_company_code, (row.extracted_rule or "")[:120], current_user.id,
    )

    if row.learning_type == "metric_definition":
        try:
            await remove_metric_learning_intent(db, learning_intent=row)
        except RuntimeMetricProposalError as exc:
            await db.rollback()
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            await db.rollback()
            logger.exception(
                "[LEARNING->KB] metric removal failed learning_intent_id=%s: %s",
                row.id, exc,
            )
            raise HTTPException(
                status_code=500,
                detail="Failed to remove the metric from governed knowledge. Please retry.",
            ) from exc
    else:
        try:
            await delete_feedback_instruction(
                scoped_company_code, row.connection_id, row.instruction_point_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "[LEARNING->KB] delete_feedback_instruction failed learning_intent_id=%s: %s",
                row.id, exc,
            )
            raise HTTPException(
                status_code=500,
                detail="Failed to remove the rule from the knowledge base. Please retry.",
            )

    row.status = "removed"
    row.reviewed_by_user_id = current_user.id
    row.reviewed_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(row)
    if row.learning_type == "metric_definition":
        await _dispatch_vector_outbox_best_effort()

    logger.info(
        "[LEARNING] REMOVED learning_intent_id=%s by user=%s company=%s",
        row.id, current_user.id, scoped_company_code,
    )

    detail = await _load_with_joins(
        db, learning_intent_id=row.id, scoped_company_code=scoped_company_code,
    )
    if detail is None:
        return _build_item_response(
            row, connection_name=None, user_name=None, user_email=None, reviewed_by_name=None,
        )
    return _build_item_response(
        detail[0],
        connection_name=detail.connection_name,
        user_name=detail.user_name,
        user_email=detail.user_email,
        reviewed_by_name=detail.reviewed_by_name,
    )
