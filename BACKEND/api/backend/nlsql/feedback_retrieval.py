"""Feedback retrieval for data-query path (feedback_node).

LangSmith @traceable wrapper so approved SQL, correction rules, and instructions
are visible as one retriever span with full payloads.
"""
from __future__ import annotations

import logging
from typing import Any

from langsmith import traceable

_log = logging.getLogger("nlsql.feedback_retrieval")

SQL_SCORE_GATE = 0.60
INSTRUCTION_SCORE_GATE = 0.60


def _log_items(label: str, items: list[dict[str, Any]], *, text_key: str) -> None:
    _log.info("[%s] %s count=%d", "feedback_retrieval", label, len(items))
    for idx, item in enumerate(items, start=1):
        text = (item.get(text_key) or item.get("text") or "")[:120]
        score = item.get("score")
        score_part = f" score={score:.3f}" if isinstance(score, (int, float)) else ""
        _log.info("[%s] %s[%d]%s text=%r", "feedback_retrieval", label, idx, score_part, text)


@traceable(run_type="retriever", name="feedback_node_retrieval")
async def fetch_feedback_context_traced(
    *,
    search_text: str,
    raw_query: str,
    company_code: str,
    connection_id: int,
    user_goal: str = "",
    top_k: int = 5,
) -> dict[str, Any]:
    """Parallel fetch from feedback SQL examples, correction rules, and instructions.

    Search uses the raw user query (not a transformed business-rule paraphrase)
    so off-topic rules do not collide on generic "finalized sales" prose.
    """
    company = (company_code or "").strip()
    search = (raw_query or search_text or "").strip()
    goal = (user_goal or "").strip()

    try:
        from nlsql.agent_core.kb_adapter import get_kb_collection_names
        cols = get_kb_collection_names(company, connection_id)
        if cols:
            _log.info(
                "[feedback_retrieval] Qdrant collections company=%s connection_id=%s: %s",
                company, connection_id, cols,
            )
    except Exception as exc:
        _log.warning("[feedback_retrieval] could not resolve collection names: %s", exc)

    approved_sql: list[dict[str, Any]] = []
    correction_rules: list[dict[str, Any]] = []
    instructions: list[dict[str, Any]] = []
    errors: list[str] = []

    try:
        from nlsql.agent_core.kb_adapter import KBAdapter

        adapter = KBAdapter()
        sql_results = await adapter.get_feedback_sql_examples(
            query=search,
            company_code=company,
            connection_id=connection_id,
            top_k=top_k,
        )
        for row in sql_results or []:
            sql = (row.get("approved_sql") or "").strip()
            score = round(float(row.get("score") or 0.0), 4)
            if not sql or score < SQL_SCORE_GATE:
                continue
            approved_sql.append({
                "source_question": row.get("user_question", ""),
                "approved_sql": sql,
                "score": score,
            })
    except Exception as exc:  # noqa: BLE001
        errors.append(f"approved_sql: {exc}")
        _log.warning("[feedback_retrieval] approved_sql fetch failed: %s", exc)

    try:
        from services.feedback_rules import get_relevant_rules

        _log.info("[feedback_retrieval] get_relevant_rules → collection=feedback_rules")
        rules = await get_relevant_rules(
            query=search,
            company_id=company,
            connection_id=connection_id,
            top_k=top_k,
        )
        for row in rules or []:
            if isinstance(row, str):
                text = row.strip()
                score = 1.0
                always_apply = False
            else:
                text = (row.get("text") or "").strip()
                score = float(row.get("score") or 0.0)
                always_apply = bool(row.get("always_apply", False))
            if not text or (score < INSTRUCTION_SCORE_GATE and not always_apply):
                continue
            correction_rules.append({
                "text": text,
                "score": round(score, 4),
                "always_apply": always_apply,
            })
    except Exception as exc:  # noqa: BLE001
        errors.append(f"correction_rules: {exc}")
        _log.warning("[feedback_retrieval] correction_rules fetch failed: %s", exc)

    try:
        from nlsql.agent_core.kb_adapter import KBAdapter

        adapter = KBAdapter()
        instr_results = await adapter.get_feedback_instructions(
            query=search,
            company_code=company,
            connection_id=connection_id,
            top_k=top_k,
        )
        for row in instr_results or []:
            text = (row.get("rule_text") or "").strip()
            score = round(float(row.get("score") or 0.0), 4)
            always_apply = bool(row.get("always_apply", False))
            if not text or (score < INSTRUCTION_SCORE_GATE and not always_apply):
                continue
            instructions.append({
                "text": text,
                "score": score,
                "sourceagent": row.get("sourceagent") or "",
                "always_apply": always_apply,
            })
    except Exception as exc:  # noqa: BLE001
        errors.append(f"instructions: {exc}")
        _log.warning("[feedback_retrieval] instructions fetch failed: %s", exc)

    _log.info(
        "[feedback_retrieval] search_text=%r raw_query=%r user_goal=%r "
        "company=%s conn=%s approved_sql=%d correction_rules=%d instructions=%d errors=%d",
        search[:80], (raw_query or "")[:80], goal[:80],
        company, connection_id,
        len(approved_sql), len(correction_rules), len(instructions), len(errors),
    )
    _log_items("approved_sql", approved_sql, text_key="approved_sql")
    _log_items("correction_rules", correction_rules, text_key="text")
    _log_items("instructions", instructions, text_key="text")

    return {
        "search_text": search,
        "raw_query": raw_query,
        "user_goal": goal,
        "company_code": company,
        "connection_id": connection_id,
        "approved_sql": approved_sql,
        "correction_rules": correction_rules,
        "instructions": instructions,
        "errors": errors,
    }
