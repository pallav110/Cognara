"""Non-Data Feedback evaluation service.

Handles feedback that corrects *company knowledge* (terminology, definitions,
SOPs, policies) rather than SQL generation.

Pipeline (called from the ingestion handler when the query is NOT a data query):
  1. Gather context — user persona summary + company knowledge block.
  2. Score + distill — a lite LLM judges relevance (0-100) and, when relevant,
     rewrites the raw comment into a clean prose business rule.
  3. The caller applies the threshold: >= threshold → save as a pending rule for
     admin review; < threshold → discard.

Approved rules reuse the existing Feedback → admin-review → upsert_feedback_instruction
path, so no new admin/storage code is required here.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any, Dict, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models import ChatMessage, User, WorkDepartment
from services.document_context import get_company_context_block
from services.llm_provider import get_llm_lite
from services.persona_service import (
    get_user_department_assignment,
    get_user_persona_preference,
)

from nlsql.non_data_feedback.tracing import traceable
from nlsql.prompts_v2 import NON_DATA_FEEDBACK_EVALUATOR_SYSTEM_PROMPT

logger = logging.getLogger(__name__)

# Common log prefix so all non-data feedback lines are greppable in one filter.
_LOG = "[non_data_feedback]"

# Relevance gate (percent). Configurable via env so admins can tune without a deploy.
try:
    NON_DATA_RELEVANCE_THRESHOLD = int(os.getenv("NON_DATA_FEEDBACK_THRESHOLD", "50"))
except (TypeError, ValueError):
    NON_DATA_RELEVANCE_THRESHOLD = 50

logger.info(
    "%s service loaded — relevance threshold=%d%% (override via NON_DATA_FEEDBACK_THRESHOLD)",
    _LOG, NON_DATA_RELEVANCE_THRESHOLD,
)


def _build_evaluator_user_prompt(
    *,
    query: str,
    assistant_answer: str,
    comment: str,
    persona_context: str,
    company_context: str,
) -> str:
    return (
        f"USER ORIGINAL QUESTION:\n{query or '(none provided)'}\n\n"
        f"AI RESPONSE:\n{assistant_answer or '(not available)'}\n\n"
        f"USER CORRECTION / FEEDBACK COMMENT:\n{comment or '(none provided)'}\n\n"
        f"USER PERSONA CONTEXT:\n{persona_context or '(none available)'}\n\n"
        f"RETRIEVED COMPANY DOCUMENTATION:\n{company_context or '(none available)'}\n"
    )


def _parse_evaluator_json(content: str) -> Dict[str, Any]:
    """Best-effort JSON parse of the evaluator response (mirrors feedback_node)."""
    raw = content or ""
    try:
        clean = re.sub(r"```[a-z]*", "", raw).strip().strip("`")
        return json.loads(clean)
    except json.JSONDecodeError:
        match = re.search(r"\{[\s\S]*\}", raw)
        if match:
            try:
                return json.loads(match.group(0))
            except json.JSONDecodeError:
                pass
    return {}


async def build_persona_summary(
    db: AsyncSession,
    *,
    user: User,
    company_code: str,
) -> str:
    """Assemble a concise persona block for the evaluator.

    Combines the user's role(s), department name, and persona preferences. All lookups
    are best-effort — any missing piece is simply omitted from the block.
    """
    user_id = getattr(user, "id", None)
    logger.debug("%s build_persona_summary START user_id=%s company=%s", _LOG, user_id, company_code)
    lines: list[str] = []

    try:
        roles = user.get_roles() if hasattr(user, "get_roles") else []
        if roles:
            lines.append(f"User Role: {', '.join(roles)}")
            logger.debug("%s persona roles=%s user_id=%s", _LOG, roles, user_id)
    except Exception as exc:  # noqa: BLE001
        logger.debug("%s role lookup failed user_id=%s: %s", _LOG, user_id, exc)

    department_name: Optional[str] = None
    try:
        assignment = await get_user_department_assignment(
            db, user_id=user.id, company_code=company_code
        )
        if assignment and assignment.department_id:
            dept = (
                await db.execute(
                    select(WorkDepartment).where(WorkDepartment.id == assignment.department_id)
                )
            ).scalar_one_or_none()
            department_name = getattr(dept, "name", None)
    except Exception as exc:  # noqa: BLE001
        logger.debug("%s department lookup failed user_id=%s: %s", _LOG, user_id, exc)
    if department_name:
        lines.append(f"Department: {department_name}")
        logger.debug("%s persona department=%r user_id=%s", _LOG, department_name, user_id)

    try:
        pref = await get_user_persona_preference(
            db, user_id=user.id, company_code=company_code
        )
        if pref:
            style = getattr(pref, "communication_style", None) or getattr(pref, "preferred_tone", None)
            if style:
                lines.append(f"Communication style: {style}")
            if getattr(pref, "output_format", None):
                lines.append(f"Output format: {pref.output_format}")
            logger.debug("%s persona pref found style=%r user_id=%s", _LOG, style, user_id)
    except Exception as exc:  # noqa: BLE001
        logger.debug("%s persona preference lookup failed user_id=%s: %s", _LOG, user_id, exc)

    summary = "\n".join(lines)
    logger.debug(
        "%s build_persona_summary DONE user_id=%s lines=%d chars=%d",
        _LOG, user_id, len(lines), len(summary),
    )
    return summary


async def fetch_assistant_answer(
    db: AsyncSession,
    message_id: Optional[int],
) -> Optional[str]:
    """Best-effort fetch of the AI's prior answer by chat message id.

    Optional context for scoring — returns None if the message can't be resolved.
    """
    if not message_id:
        logger.debug("%s fetch_assistant_answer skipped — no message_id", _LOG)
        return None
    try:
        message = (
            await db.execute(select(ChatMessage).where(ChatMessage.id == message_id))
        ).scalar_one_or_none()
        content = getattr(message, "content", None)
        logger.debug(
            "%s fetch_assistant_answer message_id=%s found=%s chars=%d",
            _LOG, message_id, content is not None, len(content or ""),
        )
        return content
    except Exception as exc:  # noqa: BLE001
        logger.debug("%s assistant answer fetch failed message_id=%s: %s", _LOG, message_id, exc)
        return None


@traceable(name="non_data_feedback.evaluate", run_type="chain")
async def evaluate_non_data_feedback(
    *,
    query: str,
    assistant_answer: str,
    comment: str,
    persona_context: str,
    company_context: str,
) -> Dict[str, Any]:
    """Score relevance (0-100) and distill a prose business rule via a lite LLM.

    Returns {"relevance_score": int, "prose_rule": str, "reasoning": str}.
    On any failure, returns a score of 0 so the caller safely discards the feedback.
    """
    user_prompt = _build_evaluator_user_prompt(
        query=query,
        assistant_answer=assistant_answer,
        comment=comment,
        persona_context=persona_context,
        company_context=company_context,
    )

    logger.info(
        "%s evaluate START query=%r comment=%r persona_chars=%d company_chars=%d "
        "assistant_chars=%d prompt_chars=%d",
        _LOG, (query or "")[:120], (comment or "")[:160],
        len(persona_context or ""), len(company_context or ""),
        len(assistant_answer or ""), len(user_prompt),
    )
    # Full prompt only at DEBUG to keep INFO logs readable but allow deep inspection.
    logger.debug("%s evaluator user prompt:\n%s", _LOG, user_prompt)

    t0 = time.perf_counter()
    try:
        response = await get_llm_lite().ainvoke(
            [
                {"role": "system", "content": NON_DATA_FEEDBACK_EVALUATOR_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ]
        )
        content = getattr(response, "content", "") or ""
        elapsed_ms = (time.perf_counter() - t0) * 1000
        logger.info("%s evaluator LLM returned in %.0fms raw_chars=%d", _LOG, elapsed_ms, len(content))
        logger.debug("%s evaluator raw response:\n%s", _LOG, content)
        data = _parse_evaluator_json(content)
        if not data:
            logger.warning(
                "%s evaluator response did not parse to JSON — defaulting score=0. raw=%r",
                _LOG, content[:300],
            )
    except Exception as exc:  # noqa: BLE001
        elapsed_ms = (time.perf_counter() - t0) * 1000
        logger.warning("%s evaluator LLM failed after %.0fms: %s", _LOG, elapsed_ms, exc)
        return {"relevance_score": 0, "prose_rule": "", "reasoning": f"evaluator error: {exc}"}

    raw_score = data.get("relevance_score", 0)
    try:
        score = int(raw_score or 0)
    except (TypeError, ValueError):
        logger.warning("%s non-numeric relevance_score=%r — coercing to 0", _LOG, raw_score)
        score = 0
    clamped = max(0, min(100, score))
    if clamped != score:
        logger.warning("%s relevance_score %d out of range — clamped to %d", _LOG, score, clamped)
    score = clamped

    prose_rule = (data.get("prose_rule") or "").strip()
    reasoning = (data.get("reasoning") or "").strip()

    # Guard: a passing score must carry a rule; otherwise treat as no usable rule.
    if score >= NON_DATA_RELEVANCE_THRESHOLD and not prose_rule:
        logger.warning(
            "%s score=%d passed threshold but prose_rule empty — demoting to 0", _LOG, score,
        )
        score = 0

    logger.info(
        "%s evaluate DONE score=%d threshold=%d rule_present=%s rule=%r reasoning=%r",
        _LOG, score, NON_DATA_RELEVANCE_THRESHOLD, bool(prose_rule),
        (prose_rule or "")[:160], (reasoning or "")[:160],
    )
    return {"relevance_score": score, "prose_rule": prose_rule, "reasoning": reasoning}


@traceable(name="non_data_feedback.process", run_type="chain")
async def process_non_data_feedback(
    db: AsyncSession,
    *,
    user: User,
    company_code: str,
    original_query: str,
    comment: str,
    message_id: Optional[int] = None,
    include_assistant_answer: bool = True,
) -> Dict[str, Any]:
    """Orchestrate context gathering + evaluation for a non-data feedback submission.

    Returns a dict:
      {
        "relevance_score": int,
        "prose_rule": str,
        "reasoning": str,
        "threshold": int,
        "passed": bool,
      }
    """
    user_id = getattr(user, "id", None)
    t0 = time.perf_counter()
    logger.info(
        "%s process START user_id=%s company=%s message_id=%s query=%r comment=%r",
        _LOG, user_id, company_code, message_id,
        (original_query or "")[:120], (comment or "")[:160],
    )

    persona_context = await build_persona_summary(db, user=user, company_code=company_code)

    try:
        company_context = await get_company_context_block(db, company_code, query_text=original_query)
    except Exception as exc:  # noqa: BLE001
        logger.warning("%s company context fetch failed company=%s: %s", _LOG, company_code, exc)
        company_context = ""
    logger.info(
        "%s context gathered user_id=%s persona_chars=%d company_chars=%d",
        _LOG, user_id, len(persona_context or ""), len(company_context or ""),
    )

    assistant_answer = ""
    if include_assistant_answer:
        assistant_answer = await fetch_assistant_answer(db, message_id) or ""

    result = await evaluate_non_data_feedback(
        query=original_query,
        assistant_answer=assistant_answer,
        comment=comment,
        persona_context=persona_context,
        company_context=company_context,
    )

    result["threshold"] = NON_DATA_RELEVANCE_THRESHOLD
    result["passed"] = result["relevance_score"] >= NON_DATA_RELEVANCE_THRESHOLD

    elapsed_ms = (time.perf_counter() - t0) * 1000
    logger.info(
        "%s process DONE user_id=%s company=%s score=%d threshold=%d passed=%s total=%.0fms",
        _LOG, user_id, company_code, result["relevance_score"],
        result["threshold"], result["passed"], elapsed_ms,
    )
    return result
