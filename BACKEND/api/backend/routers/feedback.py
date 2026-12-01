"""
Feedback Router

API endpoints for the AI Feedback & Self-Correcting Rules System.
"""
import logging
import uuid as _uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

from config.database import get_db
from core.dependencies import get_current_user
from models import User, Connection, Feedback, ChatMessage, ChatSession
from schemas import (
    FeedbackCreateRequest,
    FeedbackResolveConflictRequest,
    FeedbackResponse,
    FeedbackUpdateRequest,
)
from services.feedback_conflict import find_conflicting
from services.feedback_rules import (
    distill_rule,
    list_rules,
    update_rule,
)
from services.job_dispatcher import dispatch_feedback_regenerate
from nlsql.non_data_feedback import handle_non_data_feedback
from utils.feedback_sql import serialize_proposed_sql_entries


router = APIRouter(
    tags=["Feedback & Rules"]
)


async def _get_connection_and_owner_company(
    db: AsyncSession,
    connection_id: int,
) -> tuple[Connection, Optional[str]]:
    result = await db.execute(
        select(Connection, User.company_id)
        .outerjoin(User, User.id == Connection.user_id)
        .where(Connection.id == connection_id)
    )
    row = result.first()
    if not row:
        raise HTTPException(status_code=404, detail="Connection not found")
    return row[0], row[1]


def _enforce_connection_company_scope(
    *,
    connection_owner_company_id: Optional[str],
    current_user: User,
) -> None:
    current_user_company_id = getattr(current_user, "company_id", None)
    if (
        connection_owner_company_id
        and current_user_company_id
        and connection_owner_company_id != current_user_company_id
    ):
        raise HTTPException(
            status_code=403,
            detail="Not authorized to give feedback on this connection",
        )


@router.post("/connections/{connection_id}/feedback", response_model=FeedbackResponse)
async def submit_feedback(
    connection_id: int,
    req_body: FeedbackCreateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Submit user feedback on an AI response.

    - Users WITH can_give_feedback permission: full flow — comment ingested, rule
      distilled via LLM, stored in MySQL as pending (Qdrant only on admin accept).
    - If a live approved rule conflicts, returns 409 feedback_conflict; the draft
      stays pending until POST .../resolve-conflict. Every choice still needs admin.
    - Users WITHOUT can_give_feedback permission: lightweight signal path — no
      comment, no distillation; original_query + original_sql stored so the AI
      can learn and try a different approach next time.
    """
    # Validate connection exists
    connection, connection_owner_company_id = await _get_connection_and_owner_company(
        db,
        connection_id,
    )
    _enforce_connection_company_scope(
        connection_owner_company_id=connection_owner_company_id,
        current_user=current_user,
    )

    if req_body.session_id is not None:
        session = (
            await db.execute(
                select(ChatSession).where(
                    ChatSession.id == req_body.session_id,
                    ChatSession.user_id == current_user.id,
                )
            )
        ).scalar_one_or_none()
        if session is None:
            raise HTTPException(status_code=404, detail="Chat session not found")
        if (
            session.scope_status != "ready"
            or session.company_code != str(current_user.company_id or "")
            or session.connection_id != connection_id
            or session.database_name != connection.database
            or (str(session.schema_name or "").strip() or None)
                != (str(connection.schema_name or "").strip() or None)
        ):
            raise HTTPException(status_code=409, detail="Feedback source does not match the conversation")
        if req_body.message_id is not None:
            message = (
                await db.execute(
                    select(ChatMessage).where(
                        ChatMessage.id == req_body.message_id,
                        ChatMessage.session_id == session.id,
                        ChatMessage.connection_id == session.connection_id,
                    )
                )
            ).scalar_one_or_none()
            if message is None:
                raise HTTPException(status_code=404, detail="Chat message not found")

    has_feedback_permission = bool(current_user.can_give_feedback if hasattr(current_user, 'can_give_feedback') else 1)

    # -------------------------------------------------------------------------
    # NON-DATA FEEDBACK PATH — corrections to company knowledge / terminology
    # rather than SQL. Runs BEFORE the SQL distill/regen logic so a knowledge
    # correction never enters the SQL-candidate queue. All logic lives in the
    # nlsql.non_data_feedback package; this endpoint just delegates.
    # Returns a response (handled) or None (continue normal SQL flow).
    # -------------------------------------------------------------------------
    nd_response = await handle_non_data_feedback(
        db,
        current_user=current_user,
        req_body=req_body,
        connection_id=connection_id,
        has_feedback_permission=has_feedback_permission,
    )
    if nd_response is not None:
        return nd_response

    # -------------------------------------------------------------------------
    # LIGHTWEIGHT SIGNAL PATH — user does not have full feedback permission.
    # Store original_query + original_sql as a raw signal (no comment / rule).
    # -------------------------------------------------------------------------
    initial_review_status = "pending" if req_body.feedback_type == "not_satisfied" else "accepted"
    initial_is_active = False
    initial_reviewed_at = datetime.now(timezone.utc) if initial_review_status == "accepted" else None

    # No Qdrant write at submit time — chosen SQL is upserted into the per-company KB
    # only on Approve (admin_knowledge.py /review). We pre-allocate a deterministic
    # point_id so re-approve/regen idempotency is preserved end-to-end.
    point_id = str(_uuid.uuid4())

    rule_text: Optional[str] = None

    if has_feedback_permission and req_body.feedback_type == "not_satisfied" and req_body.comment:
        try:
            rule_text = await distill_rule(
                original_query=req_body.original_query or "",
                original_sql=req_body.original_sql or "",
                user_comment=req_body.comment,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("distill_rule failed: %s", e)
            rule_text = None

    # ── Regeneration scope ─────────────────────────────────────────────────
    # Auto-regenerate up to N candidate SQLs only when:
    #   - feedback_type is not_satisfied (satisfied skips the queue entirely)
    #   - either an original_sql was captured OR a user_comment was provided
    # Anything else gets regeneration_status='skipped' with no dispatch.
    has_signal = bool((req_body.original_sql or "").strip() or (req_body.comment or "").strip())
    will_regen = req_body.feedback_type == "not_satisfied" and has_signal
    regeneration_status = "pending" if will_regen else "skipped"

    feedback_record = Feedback(
        qdrant_point_id=point_id,
        company_id=current_user.company_id or "",
        connection_id=connection_id,
        user_id=current_user.id,
        session_id=req_body.session_id,
        message_id=req_body.message_id,
        feedback_type=req_body.feedback_type,
        user_comment=req_body.comment if has_feedback_permission else None,
        original_query=req_body.original_query,
        original_sql=req_body.original_sql,
        proposed_sql=serialize_proposed_sql_entries(req_body.proposed_sql),
        rule_text=rule_text,
        is_active=1 if initial_is_active else 0,
        review_status=initial_review_status,
        reviewed_at=initial_reviewed_at,
        regeneration_status=regeneration_status,
    )
    db.add(feedback_record)
    await db.commit()
    await db.refresh(feedback_record)

    if (
        has_feedback_permission
        and req_body.feedback_type == "not_satisfied"
        and (feedback_record.rule_text or "").strip()
    ):
        try:
            conflicts = await find_conflicting(
                db,
                query=req_body.original_query or "",
                new_rule=feedback_record.rule_text or "",
                company_code=current_user.company_id or "",
                connection_id=connection_id,
                exclude_id=feedback_record.id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("find_conflicting failed: %s", exc)
            conflicts = []
        if conflicts:
            feedback_record.regeneration_status = "skipped"
            await db.commit()
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "feedback_conflict",
                    "draft_id": feedback_record.id,
                    "new_rule": feedback_record.rule_text,
                    "existing": conflicts,
                },
            )

    if will_regen:
        print(
            f"[FEEDBACK SUBMITTED] feedback_id={feedback_record.id} "
            f"company={current_user.company_id or ''} connection_id={connection_id} "
            f"user_id={current_user.id} type={req_body.feedback_type} "
            f"point_id={point_id} -> dispatching regeneration",
            flush=True,
        )
        try:
            await dispatch_feedback_regenerate(feedback_record.id)
            print(f"[REGEN DISPATCHED] feedback_id={feedback_record.id} (auto on submit)", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"[REGEN DISPATCH FAILED] feedback_id={feedback_record.id} error={e!r}", flush=True)
            logger.warning("dispatch_feedback_regenerate failed for feedback_id=%s: %s", feedback_record.id, e)
    else:
        print(
            f"[FEEDBACK SUBMITTED] feedback_id={feedback_record.id} "
            f"company={current_user.company_id or ''} type={req_body.feedback_type} "
            f"regeneration_status={regeneration_status} (no dispatch)",
            flush=True,
        )

    return FeedbackResponse(
        id=point_id,
        feedback_type=req_body.feedback_type,
        user_comment=feedback_record.user_comment,
        original_query=req_body.original_query,
        original_sql=req_body.original_sql,
        proposed_sql=req_body.proposed_sql,
        rule_text=rule_text,
        is_active=bool(initial_is_active),
        review_status=initial_review_status,
        selected_for_context=bool(initial_is_active),
        created_at=feedback_record.created_at.isoformat() if feedback_record.created_at else "",
    )


@router.get("/connections/{connection_id}/feedback")
async def get_feedback_list(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    limit: int = 20,
    offset: Optional[str] = None,
):
    """
    List historical feedback for a connection (Admin/Settings view).
    Uses Qdrant's Scroll API with payload filtering.
    """
    # Validate connection exists
    _, connection_owner_company_id = await _get_connection_and_owner_company(
        db,
        connection_id,
    )
    _enforce_connection_company_scope(
        connection_owner_company_id=connection_owner_company_id,
        current_user=current_user,
    )

    result = await list_rules(
        company_id=current_user.company_id or "",
        connection_id=connection_id,
        limit=limit,
        offset=offset,
        db=db,
    )

    return {
        "feedback": result["rules"],
        "next_offset": result["next_offset"],
        "connection_id": connection_id,
    }


def _to_feedback_response(record: Feedback) -> FeedbackResponse:
    from utils.feedback_sql import deserialize_proposed_sql_entries

    return FeedbackResponse(
        id=record.qdrant_point_id,
        feedback_type=record.feedback_type,
        user_comment=record.user_comment,
        original_query=record.original_query,
        original_sql=record.original_sql,
        proposed_sql=deserialize_proposed_sql_entries(record.proposed_sql),
        rule_text=record.rule_text,
        is_active=bool(record.is_active),
        review_status=record.review_status or "pending",
        selected_for_context=bool(record.is_active),
        created_at=record.created_at.isoformat() if record.created_at else "",
    )


@router.post(
    "/connections/{connection_id}/feedback/{draft_id}/resolve-conflict",
    response_model=FeedbackResponse,
)
async def resolve_feedback_conflict(
    connection_id: int,
    draft_id: int,
    req_body: FeedbackResolveConflictRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Apply the user's conflict-picker choice. Every non-cancel choice stays pending for admin."""
    _, connection_owner_company_id = await _get_connection_and_owner_company(
        db,
        connection_id,
    )
    _enforce_connection_company_scope(
        connection_owner_company_id=connection_owner_company_id,
        current_user=current_user,
    )

    result = await db.execute(
        select(Feedback).where(
            Feedback.id == draft_id,
            Feedback.connection_id == connection_id,
            Feedback.company_id == (current_user.company_id or ""),
        )
    )
    draft = result.scalar_one_or_none()
    if draft is None:
        raise HTTPException(status_code=404, detail="Feedback draft not found")
    if draft.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized to resolve this feedback")
    if draft.review_status != "pending":
        raise HTTPException(status_code=409, detail="Feedback is no longer awaiting conflict resolution")

    if req_body.choice == "cancel":
        draft.review_status = "declined"
        draft.is_active = 0
        draft.regeneration_status = "skipped"
        await db.commit()
        await db.refresh(draft)
        return _to_feedback_response(draft)

    if req_body.choice == "keep_existing":
        if not req_body.existing_feedback_id:
            raise HTTPException(status_code=400, detail="existing_feedback_id is required")
        existing = await db.get(Feedback, req_body.existing_feedback_id)
        if (
            existing is None
            or existing.connection_id != connection_id
            or existing.company_id != (current_user.company_id or "")
            or not (existing.rule_text or "").strip()
        ):
            raise HTTPException(status_code=404, detail="Existing feedback rule not found")
        draft.rule_text = existing.rule_text
    elif req_body.choice == "replace_with_text":
        text = (req_body.rule_text or "").strip()
        if not text:
            raise HTTPException(status_code=400, detail="rule_text is required")
        draft.rule_text = text
    elif req_body.choice == "use_new":
        if not (draft.rule_text or "").strip():
            raise HTTPException(status_code=400, detail="Draft has no rule to keep")
    else:
        raise HTTPException(status_code=400, detail="Invalid choice")

    draft.review_status = "pending"
    draft.is_active = 0
    draft.regeneration_status = "pending"
    await db.commit()
    await db.refresh(draft)

    try:
        await dispatch_feedback_regenerate(draft.id)
        logger.info("resolve-conflict dispatched regen feedback_id=%s choice=%s", draft.id, req_body.choice)
    except Exception as exc:  # noqa: BLE001
        logger.warning("resolve-conflict regen dispatch failed feedback_id=%s: %s", draft.id, exc)

    return _to_feedback_response(draft)


@router.patch("/feedback/{point_id}")
async def update_feedback(
    point_id: str,
    req_body: FeedbackUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Admin override to disable or edit a feedback rule.

    MySQL row update is authoritative. Qdrant sync is best-effort:
      - For NEW (post-regen) rows the point lives in the per-company
        knowledge_base_{company_code} collection (only after Approve), so
        we mirror is_active/rule_text changes there if it exists.
      - For LEGACY rows that still live in the global `feedback_rules`
        collection, the deprecated update_rule helper handles them.
      - When neither exists (e.g. row was submitted post-refactor but
        never approved), we still apply the MySQL change and return ok.
    """
    if (
        req_body.is_active is None
        and req_body.rule_text is None
        and req_body.proposed_sql is None
        and req_body.review_notes is None
    ):
        raise HTTPException(status_code=400, detail="No updates provided")

    # ── MySQL update (authoritative) ────────────────────────────────────────
    result = await db.execute(
        select(Feedback).where(Feedback.qdrant_point_id == point_id)
    )
    feedback_record = result.scalar_one_or_none()
    if feedback_record is None:
        raise HTTPException(status_code=404, detail="Feedback rule not found")

    if req_body.is_active is not None:
        feedback_record.is_active = 1 if req_body.is_active else 0
        feedback_record.review_status = "accepted" if req_body.is_active else "declined"
        feedback_record.reviewed_at = datetime.now(timezone.utc)
        feedback_record.reviewed_by_user_id = current_user.id
    if req_body.rule_text is not None:
        feedback_record.rule_text = req_body.rule_text
    if req_body.proposed_sql is not None:
        feedback_record.proposed_sql = serialize_proposed_sql_entries(req_body.proposed_sql)
    if req_body.review_notes is not None:
        feedback_record.review_notes = req_body.review_notes
    await db.commit()

    # ── Qdrant sync (best-effort) ────────────────────────────────────────────
    qdrant_synced = False
    qdrant_error: Optional[str] = None
    try:
        await update_rule(
            point_id=point_id,
            is_active=req_body.is_active,
            rule_text=req_body.rule_text,
            proposed_sql=req_body.proposed_sql,
        )
        qdrant_synced = True
    except Exception as e:  # noqa: BLE001
        qdrant_error = str(e)
        logger.info(
            "PATCH /feedback/%s: legacy Qdrant update unavailable (post-deprecation): %s",
            point_id, e,
        )

    return {
        "message": "Feedback rule updated successfully",
        "point_id": point_id,
        "qdrant_synced": qdrant_synced,
        "qdrant_error": qdrant_error,
        "updates": {
            "is_active": req_body.is_active,
            "rule_text": req_body.rule_text,
            "proposed_sql": req_body.proposed_sql,
            "review_notes": req_body.review_notes,
        }
    }
