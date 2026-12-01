"""Connection-scoped feedback summary.

Mirrors document_summary_service: individual Feedback rows stay the source of
truth; this module rebuilds one derived SQL aggregate per
(company_code, connection_id) from all live admin-approved rules.

feedback_node reads the precomputed row alongside top-k semantic neighbors so
long-tail rules past k=5 are not lost.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models import Feedback, FeedbackConnectionSummary
from services.llm_provider import get_llm_lite

logger = logging.getLogger(__name__)

SUMMARY_STATUS_NONE = "none"
SUMMARY_STATUS_PENDING = "pending"
SUMMARY_STATUS_READY = "ready"
SUMMARY_STATUS_FAILED = "failed"

_MAX_RULES_FOR_LLM = 80
_MAX_CHARS_PER_RULE = 400
_MAX_SUMMARY_CHARS = 8_000

_SUMMARY_PROMPT = """You maintain a connection-level policy summary for an AI SQL agent.

Given ALL live admin-approved feedback rules for one database connection, write
ONE concise structured summary the agent can use when answering future questions.

Each item has:
- example_question: the one user question that produced this rule (CONTEXT ONLY)
- rule: the durable policy to keep

Output ONLY this shape (plain text, no markdown fences):

MUST:
- ...

NEVER:
- ...

FILTERS / JOINS:
- ...

CONFLICTS:
- ... (only if two live rules still disagree; do not invent a winner)

NOTES:
- ...

MUST / NEVER / FILTERS rules (strict):
- MUST contains ONLY durable policy from the `rule` text: which tables, columns,
  status filters, exclusions, or join rules always apply to that class of question.
- NEVER copy details that exist only in `example_question` and are not in `rule`.
  That includes date windows ("this week", "starting from monday", "last month"),
  limits, sort order, specific metric wording, and other one-off query filters.
- Generalize. Example: question "proposals this week starting from monday" +
  rule "whenever I ask for proposals, only give closed ones" → MUST is
  "proposals: status = closed". Do NOT mention this week or Monday.
- Cover every rule that matters; do not drop rare but critical constraints.
- Prefer table/column names and filter logic from the rules. Do NOT invent schema.
- If rules conflict, list them under CONFLICTS — do not silently merge.
- Keep the whole summary under 1500 words.
- If there are no useful rules, output a single line: NO_LIVE_RULES

Live approved feedbacks:
{rules_blob}
"""


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _trace(msg: str, **fields: Any) -> None:
    """Structured, greppable trace for the feedback-summary path."""
    parts = " ".join(f"{k}={v!r}" for k, v in fields.items())
    line = f"[FEEDBACK SUMMARY] {msg}" + (f" {parts}" if parts else "")
    logger.info(line)


def _rule_blob(rows: list[Feedback]) -> str:
    parts: list[str] = []
    for row in rows[:_MAX_RULES_FOR_LLM]:
        rule = (row.rule_text or "").strip()
        if not rule:
            continue
        question = (row.original_query or "").strip()
        chunk = (
            f"[id={row.id}]\n"
            f"example_question (context only, not policy): {question[:200]!r}\n"
            f"rule (durable policy): {rule[:_MAX_CHARS_PER_RULE]}"
        )
        parts.append(chunk)
    return "\n\n".join(parts)


async def _llm_summarize(rules_blob: str) -> str:
    prompt = _SUMMARY_PROMPT.format(rules_blob=rules_blob[:60_000])
    _trace("llm_summarize start", blob_chars=len(rules_blob), prompt_chars=len(prompt))
    response = await get_llm_lite().ainvoke([{"role": "user", "content": prompt}])
    text = (getattr(response, "content", "") or "").strip()
    text = re.sub(r"```[a-z]*", "", text).strip().strip("`").strip()
    truncated = False
    if len(text) > _MAX_SUMMARY_CHARS:
        text = text[:_MAX_SUMMARY_CHARS].rstrip() + "\n…(truncated)"
        truncated = True
    _trace(
        "llm_summarize done",
        summary_chars=len(text),
        truncated=truncated,
        preview=(text[:160].replace("\n", " ") if text else ""),
    )
    return text


async def _load_or_create_row(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
) -> FeedbackConnectionSummary:
    result = await db.execute(
        select(FeedbackConnectionSummary).where(
            FeedbackConnectionSummary.company_code == company_code,
            FeedbackConnectionSummary.connection_id == connection_id,
        )
    )
    row = result.scalar_one_or_none()
    if row is not None:
        _trace(
            "row loaded",
            company=company_code,
            connection_id=connection_id,
            status=row.status,
            feedback_count=row.feedback_count,
            summary_chars=len(row.summary_text or ""),
        )
        return row
    row = FeedbackConnectionSummary(
        company_code=company_code,
        connection_id=connection_id,
        summary_text=None,
        feedback_ids=[],
        feedback_count=0,
        status=SUMMARY_STATUS_NONE,
        error=None,
        updated_at=_now_utc(),
    )
    db.add(row)
    await db.flush()
    _trace("row created", company=company_code, connection_id=connection_id)
    return row


async def list_live_feedback_rows(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
) -> list[Feedback]:
    result = await db.execute(
        select(Feedback)
        .where(
            Feedback.company_id == company_code,
            Feedback.connection_id == connection_id,
            Feedback.review_status == "accepted",
            Feedback.is_active == 1,
            Feedback.feedback_type == "not_satisfied",
            Feedback.rule_text.isnot(None),
            Feedback.rule_text != "",
        )
        .order_by(Feedback.id.asc())
    )
    rows = list(result.scalars().all())
    _trace(
        "live feedbacks loaded",
        company=company_code,
        connection_id=connection_id,
        count=len(rows),
        ids=[r.id for r in rows[:40]],
        truncated_ids=len(rows) > 40,
    )
    return rows


async def rebuild_connection_feedback_summary(
    db: AsyncSession,
    company_code: str,
    connection_id: int,
) -> FeedbackConnectionSummary:
    """Full rebuild from all live accepted feedbacks for this connection."""
    company = (company_code or "").strip()
    if not company or not connection_id:
        raise ValueError("company_code and connection_id are required")

    _trace("rebuild start", company=company, connection_id=connection_id)

    row = await _load_or_create_row(db, company_code=company, connection_id=connection_id)
    prev_status = row.status
    prev_count = row.feedback_count
    row.status = SUMMARY_STATUS_PENDING
    row.error = None
    row.updated_at = _now_utc()
    await db.flush()
    _trace(
        "rebuild marked pending",
        company=company,
        connection_id=connection_id,
        prev_status=prev_status,
        prev_count=prev_count,
    )

    live = await list_live_feedback_rows(
        db, company_code=company, connection_id=connection_id,
    )
    ids = [r.id for r in live]

    if not live:
        row.summary_text = None
        row.feedback_ids = []
        row.feedback_count = 0
        row.status = SUMMARY_STATUS_NONE
        row.error = None
        row.updated_at = _now_utc()
        _trace(
            "rebuild cleared — no live rules",
            company=company,
            connection_id=connection_id,
            status=row.status,
        )
        return row

    if len(live) > _MAX_RULES_FOR_LLM:
        _trace(
            "rebuild truncating rules for LLM",
            company=company,
            connection_id=connection_id,
            live_count=len(live),
            max_rules=_MAX_RULES_FOR_LLM,
        )

    rules_blob = _rule_blob(live)
    _trace(
        "rebuild rules blob ready",
        company=company,
        connection_id=connection_id,
        live_count=len(live),
        blob_chars=len(rules_blob),
    )
    try:
        summary = await _llm_summarize(rules_blob)
        if not summary or summary.strip() == "NO_LIVE_RULES":
            row.summary_text = None
            row.feedback_ids = ids
            row.feedback_count = len(ids)
            row.status = SUMMARY_STATUS_NONE
            row.error = None
            _trace(
                "rebuild LLM returned empty / NO_LIVE_RULES",
                company=company,
                connection_id=connection_id,
                feedback_count=len(ids),
                status=row.status,
            )
        else:
            row.summary_text = summary
            row.feedback_ids = ids
            row.feedback_count = len(ids)
            row.status = SUMMARY_STATUS_READY
            row.error = None
            _trace(
                "rebuild OK",
                company=company,
                connection_id=connection_id,
                feedback_count=len(ids),
                feedback_ids=ids[:40],
                truncated_ids=len(ids) > 40,
                status=row.status,
                summary_chars=len(summary),
                summary_preview=summary[:200].replace("\n", " "),
            )
        row.updated_at = _now_utc()
        return row
    except Exception as exc:  # noqa: BLE001
        row.status = SUMMARY_STATUS_FAILED
        row.error = str(exc)[:1000]
        row.feedback_ids = ids
        row.feedback_count = len(ids)
        row.updated_at = _now_utc()
        logger.exception(
            "[FEEDBACK SUMMARY] rebuild failed company=%s connection_id=%s",
            company, connection_id,
        )
        return row


def _admin_summary_payload(
    *,
    company_code: str,
    connection_id: int,
    row: Optional[FeedbackConnectionSummary],
) -> dict[str, Any]:
    """Full status payload for admin UI (any status, including missing row)."""
    if row is None:
        return {
            "company_code": company_code,
            "connection_id": int(connection_id),
            "status": SUMMARY_STATUS_NONE,
            "feedback_count": 0,
            "feedback_ids": [],
            "summary_text": None,
            "updated_at": None,
            "error": None,
        }
    return {
        "company_code": company_code,
        "connection_id": int(connection_id),
        "status": (row.status or SUMMARY_STATUS_NONE).strip() or SUMMARY_STATUS_NONE,
        "feedback_count": int(row.feedback_count or 0),
        "feedback_ids": list(row.feedback_ids or []),
        "summary_text": (row.summary_text or "").strip() or None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "error": (row.error or "").strip() or None,
    }


async def get_connection_feedback_summary_admin(
    db: AsyncSession,
    company_code: str,
    connection_id: int,
) -> dict[str, Any]:
    """Return summary row for admin UI regardless of ready/pending/failed/none."""
    company = (company_code or "").strip()
    if not company or not connection_id:
        return _admin_summary_payload(
            company_code=company or "",
            connection_id=int(connection_id or 0),
            row=None,
        )
    result = await db.execute(
        select(FeedbackConnectionSummary).where(
            FeedbackConnectionSummary.company_code == company,
            FeedbackConnectionSummary.connection_id == connection_id,
        )
    )
    row = result.scalar_one_or_none()
    payload = _admin_summary_payload(
        company_code=company,
        connection_id=connection_id,
        row=row,
    )
    _trace(
        "admin get",
        company=company,
        connection_id=connection_id,
        status=payload["status"],
        feedback_count=payload["feedback_count"],
        summary_chars=len(payload["summary_text"] or ""),
    )
    return payload


async def get_connection_feedback_summary(
    db: AsyncSession,
    company_code: str,
    connection_id: int,
) -> Optional[dict[str, Any]]:
    """Return ready summary payload, or None if absent / not ready."""
    company = (company_code or "").strip()
    if not company or not connection_id:
        _trace("get skipped — missing company or connection_id", company=company, connection_id=connection_id)
        return None
    result = await db.execute(
        select(FeedbackConnectionSummary).where(
            FeedbackConnectionSummary.company_code == company,
            FeedbackConnectionSummary.connection_id == connection_id,
        )
    )
    row = result.scalar_one_or_none()
    if row is None:
        _trace("get miss — no row", company=company, connection_id=connection_id)
        return None
    if row.status != SUMMARY_STATUS_READY:
        _trace(
            "get miss — not ready",
            company=company,
            connection_id=connection_id,
            status=row.status,
            feedback_count=row.feedback_count,
            error=(row.error or "")[:200] or None,
        )
        return None
    text = (row.summary_text or "").strip()
    if not text:
        _trace(
            "get miss — ready but empty text",
            company=company,
            connection_id=connection_id,
            feedback_count=row.feedback_count,
        )
        return None
    payload = {
        "summary_text": text,
        "feedback_ids": list(row.feedback_ids or []),
        "feedback_count": int(row.feedback_count or 0),
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }
    _trace(
        "get hit",
        company=company,
        connection_id=connection_id,
        feedback_count=payload["feedback_count"],
        feedback_ids=(payload["feedback_ids"] or [])[:40],
        summary_chars=len(text),
        updated_at=payload["updated_at"],
    )
    return payload


async def list_connections_needing_summary(
    db: AsyncSession,
    company_code: Optional[str] = None,
) -> list[tuple[str, int]]:
    """Distinct (company_code, connection_id) pairs that have live accepted rules."""
    stmt = (
        select(Feedback.company_id, Feedback.connection_id)
        .where(
            Feedback.review_status == "accepted",
            Feedback.is_active == 1,
            Feedback.feedback_type == "not_satisfied",
            Feedback.rule_text.isnot(None),
            Feedback.rule_text != "",
        )
        .distinct()
    )
    if company_code:
        stmt = stmt.where(Feedback.company_id == company_code)
    result = await db.execute(stmt)
    out: list[tuple[str, int]] = []
    for company_id, connection_id in result.all():
        if company_id and connection_id:
            out.append((str(company_id), int(connection_id)))
    _trace(
        "list connections needing summary",
        company_filter=company_code,
        pair_count=len(out),
        pairs=out[:30],
        truncated=len(out) > 30,
    )
    return out
