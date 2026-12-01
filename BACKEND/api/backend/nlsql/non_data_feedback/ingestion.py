"""Non-data feedback ingestion handler.

This is the submit-time branch of the feedback flow for corrections to company
knowledge / terminology (rather than SQL). It is invoked from the shared
``POST /connections/{id}/feedback`` endpoint, which delegates here before its
SQL distill/regen logic so a knowledge correction never enters the SQL queue.

Flow:
  1. Eligibility gate — negative feedback + comment + original query from a
     permitted user.
  2. Classify the original query; only non-(data/informational/meta) intents
     are handled here.
  3. Evaluate relevance + distill a prose rule (service.process_non_data_feedback).
  4. < threshold → reject (HTTP 400, discarded). >= threshold → persist a pending
     Feedback row for admin review and return the created record.

Returns:
  - FeedbackResponse  → caller should return it directly (handled here).
  - None              → not a non-data submission; caller continues normal flow.
Raises:
  - HTTPException(400) on rejection, HTTPException(500) on persistence failure.
"""
from __future__ import annotations

import logging
import uuid as _uuid

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from models import Feedback, User
from schemas import FeedbackCreateRequest, FeedbackResponse

from nlsql.non_data_feedback.service import process_non_data_feedback

logger = logging.getLogger(__name__)


async def handle_non_data_feedback(
    db: AsyncSession,
    *,
    current_user: User,
    req_body: FeedbackCreateRequest,
    connection_id: int,
    has_feedback_permission: bool,
) -> FeedbackResponse | None:
    """Handle a potential non-data (company knowledge) feedback submission.

    Returns a FeedbackResponse when this submission was handled as non-data
    feedback (the caller should return it). Returns None when the submission is
    not non-data feedback and the caller should continue its normal SQL flow.
    """
    # ── Eligibility gate ──────────────────────────────────────────────────────
    # Negative feedback with a comment from a permitted user whose ORIGINAL
    # question was NOT a data query. The query is classified once; any
    # non-(data_query|informational|meta) intent routes here (widest gate).
    eligible = (
        has_feedback_permission
        and req_body.feedback_type == "not_satisfied"
        and bool((req_body.comment or "").strip())
        and bool((req_body.original_query or "").strip())
    )
    logger.info(
        "[non_data_feedback] gate check user=%s connection=%s eligible=%s "
        "(has_perm=%s type=%s has_comment=%s has_query=%s)",
        current_user.id, connection_id, eligible,
        has_feedback_permission, req_body.feedback_type,
        bool((req_body.comment or "").strip()), bool((req_body.original_query or "").strip()),
    )
    if not eligible:
        return None

    try:
        from nlsql.agent_core.router import unified_router_classifier
        decision = await unified_router_classifier(query=req_body.original_query or "")
        intent = getattr(decision, "intent", "data_query")
    except Exception as e:  # noqa: BLE001
        logger.warning("[non_data_feedback] classification failed, treating as data: %s", e)
        intent = "data_query"

    is_data = intent in ("data_query", "informational", "meta")
    logger.info(
        "[non_data_feedback] classified user=%s intent=%s is_data=%s → %s",
        current_user.id, intent, is_data,
        "SQL path" if is_data else "NON-DATA path",
    )
    if is_data:
        return None

    company_code = current_user.company_id or ""
    logger.info(
        "[non_data_feedback] entering evaluation user=%s company=%s connection=%s message_id=%s",
        current_user.id, company_code, connection_id, req_body.message_id,
    )
    eval_result = await process_non_data_feedback(
        db,
        user=current_user,
        company_code=company_code,
        original_query=req_body.original_query or "",
        comment=req_body.comment or "",
        message_id=req_body.message_id,
    )
    score = eval_result["relevance_score"]
    prose_rule = eval_result["prose_rule"]

    if not eval_result["passed"]:
        logger.info(
            "[non_data_feedback] DISCARDED company=%s user=%s score=%d threshold=%d "
            "intent=%s reasoning=%r comment=%r",
            company_code, current_user.id, score, eval_result["threshold"], intent,
            (eval_result.get("reasoning") or "")[:160], (req_body.comment or "")[:160],
        )
        raise HTTPException(
            status_code=400,
            detail=(
                f"Feedback rejected and discarded: relevance score {score}% is "
                f"below the {eval_result['threshold']}% threshold for company knowledge."
            ),
        )

    nd_point_id = str(_uuid.uuid4())
    logger.info(
        "[non_data_feedback] ACCEPTED company=%s user=%s score=%d point_id=%s "
        "→ persisting pending rule", company_code, current_user.id, score, nd_point_id,
    )
    nd_record = Feedback(
        qdrant_point_id=nd_point_id,
        company_id=company_code,
        connection_id=connection_id,
        user_id=current_user.id,
        session_id=req_body.session_id,
        message_id=req_body.message_id,
        feedback_type="not_satisfied",
        user_comment=req_body.comment,
        original_query=req_body.original_query,
        original_sql=None,
        proposed_sql=None,
        rule_text=prose_rule,
        relevance_score=score,
        is_active=0,
        review_status="pending",
        reviewed_at=None,
        regeneration_status="skipped",
        review_notes=f"[non_data] Relevance: {score}%",
    )
    db.add(nd_record)
    try:
        await db.commit()
        await db.refresh(nd_record)
    except Exception as e:  # noqa: BLE001
        await db.rollback()
        logger.exception(
            "[non_data_feedback] DB commit failed company=%s user=%s point_id=%s: %s",
            company_code, current_user.id, nd_point_id, e,
        )
        raise HTTPException(
            status_code=500,
            detail="Failed to persist non-data feedback. Please retry.",
        )

    logger.info(
        "[non_data_feedback] PENDING company=%s user=%s feedback_id=%s point_id=%s "
        "score=%d regen=skipped review_status=pending rule=%r",
        company_code, current_user.id, nd_record.id, nd_point_id, score,
        (prose_rule or "")[:120],
    )

    return FeedbackResponse(
        id=nd_point_id,
        feedback_type="not_satisfied",
        user_comment=nd_record.user_comment,
        original_query=req_body.original_query,
        original_sql=None,
        proposed_sql=None,
        rule_text=prose_rule,
        is_active=False,
        review_status="pending",
        selected_for_context=False,
        created_at=nd_record.created_at.isoformat() if nd_record.created_at else "",
    )
