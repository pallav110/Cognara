"""Retrieval + prompt-injection helpers for admin-approved company knowledge.

Approved non-data feedback rules are stored in the Qdrant
``feedback_instruction_{company_code}`` collection (written on admin accept).
These helpers fetch the rules relevant to a user's question and format them into
a high-priority block that the company-info responder injects into its LLM
prompt, so admin-verified terminology/definitions override generic descriptions.

Best-effort by design: every failure path returns empty so company-info answers
never break when retrieval is unavailable.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from nlsql.non_data_feedback.tracing import traceable

_log = logging.getLogger("nlsql.non_data_feedback.retrieval")

_LOG = "[non_data_feedback.retrieval]"


def parse_connection_id(connection_id: str | int | None) -> Optional[int]:
    """Normalize connection_id from state (may be str) to int for KB retrieval."""
    if connection_id is None:
        return None
    try:
        return int(connection_id)
    except (TypeError, ValueError):
        return None


@traceable(name="non_data_feedback.fetch_approved_knowledge", run_type="retriever")
async def fetch_approved_company_knowledge(
    *,
    query: str,
    company_code: str,
    connection_id: int | None = None,
) -> list[dict[str, Any]]:
    """Best-effort retrieval of admin-approved feedback instructions from Qdrant.

    Uses the same path as the SQL feedback pipeline (KBAdapter → search_feedback_instructions).
    Returns [] on any failure so company-info answers never break.
    """
    if not company_code or not (query or "").strip() or connection_id is None:
        _log.debug(
            "%s instruction fetch skipped — company_code=%r query_empty=%s connection_id=%r",
            _LOG, company_code, not bool((query or "").strip()), connection_id,
        )
        return []

    _log.info(
        "%s fetching approved instructions company=%s connection_id=%s query=%r",
        _LOG, company_code, connection_id, (query or "")[:120],
    )
    try:
        from nlsql.agent_core.kb_adapter import KBAdapter

        results = await KBAdapter().get_feedback_instructions(
            query=query,
            company_code=company_code,
            connection_id=connection_id,
            top_k=5,
        )
        instructions = [dict(r) for r in (results or []) if r]
        _log.info(
            "%s fetched %d approved instruction(s) company=%s",
            _LOG, len(instructions), company_code,
        )
        for i, instr in enumerate(instructions):
            _log.info(
                "%s instruction[%d] score=%.3f rule=%r source_q=%r",
                _LOG, i,
                float(instr.get("score") or 0.0),
                (instr.get("rule_text") or "")[:160],
                (instr.get("source_question") or "")[:80],
            )
        return instructions
    except Exception as exc:  # noqa: BLE001
        _log.warning(
            "%s instruction fetch failed company=%s: %s",
            _LOG, company_code, exc,
        )
        return []


def format_approved_knowledge_block(instructions: list[dict[str, Any]]) -> str:
    """Format retrieved feedback instructions for injection into the LLM prompt."""
    lines: list[str] = []
    for i, instr in enumerate(instructions, 1):
        rule = (instr.get("rule_text") or "").strip()
        if not rule:
            continue
        source_q = (instr.get("source_question") or "").strip()
        entry = f"{i}. {rule}"
        if source_q:
            entry += f" (from feedback on: {source_q})"
        lines.append(entry)
    if not lines:
        return ""
    return (
        "Approved Company Knowledge (admin-verified — ABSOLUTE OVERRIDE when relevant):\n"
        + "\n".join(lines)
    )
