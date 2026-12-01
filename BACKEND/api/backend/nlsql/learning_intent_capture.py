"""Capture is_learning messages as pending rows for admin review.

Best-effort only — failures are logged and never block the user-facing response.
"""
from __future__ import annotations

import logging
import json
import uuid as _uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from models import LearningIntent

_log = logging.getLogger("nlsql.learning_intent_capture")


def _parse_int(value: Any, default: int = 0) -> int:
    try:
        return int(value) if value is not None and str(value).strip() else default
    except (TypeError, ValueError):
        return default


async def _resolve_rule_fields(
    query: str,
    *,
    extracted_rule: str,
    learning_type: str,
) -> tuple[str, str]:
    """Fill missing rule fields via the learning classifier when needed."""
    rule = (extracted_rule or "").strip()
    ltype = (learning_type or "none").strip() or "none"

    if rule and ltype != "none":
        return rule, ltype

    try:
        from nlsql.agent_core.nodes.learning_classifier import _run_llm_classifier

        result = await _run_llm_classifier(query)
        if not rule:
            rule = (result.extracted_rule or query).strip()
        if ltype in ("", "none"):
            ltype = (result.learning_type or "table_mapping").strip() or "table_mapping"
    except Exception as exc:  # noqa: BLE001
        _log.warning("[learning_intent_capture] classifier fallback failed: %s", exc)
        if not rule:
            rule = query.strip()
        if ltype in ("", "none"):
            ltype = "table_mapping"

    return rule, ltype


async def capture_pending_learning_intent(
    db: AsyncSession | None,
    *,
    company_code: str,
    connection_id: Any,
    user_id: Any,
    original_query: str,
    extracted_rule: str = "",
    learning_type: str = "none",
    session_id: int | None = None,
    message_id: int | None = None,
    is_admin: bool = False,
) -> None:
    """Insert a learning_intents row.

    Admins get status='approved' and the rule is written to Qdrant immediately.
    Regular users get status='pending' and must wait for admin review.
    """
    _log.info(
        "[learning_intent_capture] start company=%r conn=%s user=%s is_admin=%s "
        "query=%r extracted_rule=%r learning_type=%r session=%s",
        company_code, connection_id, user_id, is_admin,
        (original_query or "")[:120], (extracted_rule or "")[:120], learning_type, session_id,
    )
    if db is None:
        _log.debug("[learning_intent_capture] skipped — no db session")
        return

    query = (original_query or "").strip()
    if not query:
        return

    company = (company_code or "").strip()
    conn_id = _parse_int(connection_id)
    uid = _parse_int(user_id)
    if not company or not conn_id or not uid:
        _log.warning(
            "[learning_intent_capture] skipped — missing scope company=%r conn=%s user=%s",
            company, conn_id, uid,
        )
        return

    try:
        rule, ltype = await _resolve_rule_fields(
            query,
            extracted_rule=extracted_rule,
            learning_type=learning_type,
        )
        _log.info(
            "[learning_intent_capture] resolved rule=%r learning_type=%r",
            rule[:120], ltype,
        )
        if not rule:
            rule = query

        status = "approved" if is_admin else "pending"
        instruction_point_id = str(_uuid.uuid4())
        now = datetime.now(timezone.utc) if is_admin else None

        record = LearningIntent(
            company_id=company,
            connection_id=conn_id,
            user_id=uid,
            session_id=session_id,
            message_id=message_id,
            original_query=query,
            learning_type=ltype,
            extracted_rule=rule,
            status=status,
            instruction_point_id=instruction_point_id,
            reviewed_by_user_id=uid if is_admin else None,
            reviewed_at=now,
        )
        db.add(record)
        await db.commit()
        _log.info(
            "[learning_intent_capture] %s id=%s company=%s conn=%s type=%s rule=%r",
            status, record.id, company, conn_id, ltype, rule[:120],
        )
    except Exception as exc:  # noqa: BLE001
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass
        _log.warning("[learning_intent_capture] persist failed: %s", exc)
        return

    # Admin rules go live immediately — write to Qdrant without waiting for review.
    if is_admin:
        try:
            from services.vector_db import upsert_feedback_instruction

            await upsert_feedback_instruction(
                company_code=company,
                connection_id=conn_id,
                rule_id=instruction_point_id,
                rule_text=rule,
                source_question=query,
                extra_payload={
                    "sourceagent": "learning_queue",
                    "learning_intent_id": record.id,
                    "learning_type": ltype,
                    "auto_approved": True,
                    "approved_by_user_id": uid,
                    "session_id": session_id,
                    "message_id": message_id,
                },
            )
            _log.info(
                "[learning_intent_capture] admin rule written to KB company=%s conn=%s rule=%r",
                company, conn_id, rule[:120],
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning(
                "[learning_intent_capture] admin KB write failed (rule saved as approved in DB): %s", exc
            )


async def capture_pending_metric_clarification(
    db: AsyncSession | None,
    *,
    company_code: str,
    connection_id: Any,
    user_id: Any,
    original_query: str,
    binding: dict[str, Any],
    clarification_question: str,
    clarification_answer: str,
    session_id: int | None = None,
) -> int | None:
    """Persist a structured metric proposal without making it authoritative."""
    if db is None:
        return None
    company = (company_code or "").strip()
    conn_id = _parse_int(connection_id)
    uid = _parse_int(user_id)
    metric_name = str(binding.get("metric_name") or "").strip()
    table = str(binding.get("table") or "").strip()
    column = str(binding.get("column") or "").strip()
    aggregation = str(binding.get("aggregation") or "").strip().upper()
    if not all((company, conn_id, uid, metric_name, table, column, aggregation)):
        _log.warning(
            "[metric_clarification_capture] skipped invalid scope/binding company=%r conn=%s user=%s binding=%s",
            company, conn_id, uid, binding,
        )
        return None

    proposal = {
        "metric_name": metric_name,
        "table": table,
        "column": column,
        "aggregation": aggregation,
        "formula": str(binding.get("formula") or ""),
        "null_handling": str(binding.get("null_handling") or "IGNORE"),
        "bound": True,
        "clarification_question": clarification_question,
        "clarification_answer": clarification_answer,
        "source": "runtime_metric_clarification",
    }
    proposal_json = json.dumps(proposal, sort_keys=True)
    rule = (
        f"{metric_name} means {aggregation} of {table}.{column}. "
        f"User clarification: {clarification_answer}"
    )
    try:
        existing_rows = (
            await db.execute(
                select(LearningIntent).where(
                    LearningIntent.company_id == company,
                    LearningIntent.connection_id == conn_id,
                    LearningIntent.user_id == uid,
                    LearningIntent.session_id == session_id,
                    LearningIntent.learning_type == "metric_definition",
                    LearningIntent.original_query == (original_query or "").strip(),
                    LearningIntent.status.in_(["pending", "approved"]),
                ).order_by(LearningIntent.id.desc())
            )
        ).scalars().all()
        for existing in existing_rows:
            if existing.proposal_json == proposal_json:
                return int(existing.id)
            if existing.status == "pending":
                existing.extracted_rule = rule
                existing.proposal_json = proposal_json
                await db.commit()
                await db.refresh(existing)
                return int(existing.id)

        record = LearningIntent(
            company_id=company,
            connection_id=conn_id,
            user_id=uid,
            session_id=session_id,
            original_query=(original_query or metric_name).strip(),
            learning_type="metric_definition",
            extracted_rule=rule,
            proposal_json=proposal_json,
            status="pending",
            instruction_point_id=str(_uuid.uuid4()),
        )
        db.add(record)
        await db.commit()
        await db.refresh(record)
        _log.info(
            "[metric_clarification_capture] pending id=%s company=%s conn=%s metric=%s table=%s column=%s aggregation=%s",
            record.id, company, conn_id, metric_name, table, column, aggregation,
        )
        return int(record.id)
    except Exception as exc:  # noqa: BLE001
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass
        _log.warning("[metric_clarification_capture] persist failed: %s", exc)
        return None


async def capture_pending_dimension_clarification(
    db: AsyncSession | None,
    *,
    company_code: str,
    connection_id: Any,
    user_id: Any,
    original_query: str,
    binding: dict[str, Any],
    clarification_question: str,
    clarification_answer: str,
    session_id: int | None = None,
) -> int | None:
    """Persist a structured dimension mapping proposal for governed review."""
    if db is None:
        return None
    company = (company_code or "").strip()
    conn_id = _parse_int(connection_id)
    uid = _parse_int(user_id)
    dimension_name = str(binding.get("dimension_name") or "").strip()
    table = str(binding.get("table") or "").strip()
    column = str(binding.get("column") or "").strip()
    if not all((company, conn_id, uid, dimension_name, table, column)):
        return None

    proposal = {
        "dimension_name": dimension_name,
        "table": table,
        "column": column,
        "bound": True,
        "clarification_question": clarification_question,
        "clarification_answer": clarification_answer,
        "source": "runtime_dimension_clarification",
    }
    proposal_json = json.dumps(proposal, sort_keys=True)
    rule = f"When '{dimension_name}' is requested as a breakdown, use {table}.{column}."
    try:
        existing_rows = (
            await db.execute(
                select(LearningIntent).where(
                    LearningIntent.company_id == company,
                    LearningIntent.connection_id == conn_id,
                    LearningIntent.user_id == uid,
                    LearningIntent.session_id == session_id,
                    LearningIntent.learning_type == "dimension_mapping",
                    LearningIntent.original_query == (original_query or "").strip(),
                    LearningIntent.status.in_(["pending", "approved"]),
                ).order_by(LearningIntent.id.desc())
            )
        ).scalars().all()
        for existing in existing_rows:
            if existing.proposal_json == proposal_json:
                return int(existing.id)
            if existing.status == "pending":
                existing.extracted_rule = rule
                existing.proposal_json = proposal_json
                await db.commit()
                await db.refresh(existing)
                return int(existing.id)

        record = LearningIntent(
            company_id=company,
            connection_id=conn_id,
            user_id=uid,
            session_id=session_id,
            original_query=(original_query or dimension_name).strip(),
            learning_type="dimension_mapping",
            extracted_rule=rule,
            proposal_json=proposal_json,
            status="pending",
            instruction_point_id=str(_uuid.uuid4()),
        )
        db.add(record)
        await db.commit()
        await db.refresh(record)
        return int(record.id)
    except Exception as exc:  # noqa: BLE001
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass
        _log.warning("[dimension_clarification_capture] persist failed: %s", exc)
        return None
