"""Retrieve approved feedback/learning instructions for non-data inline replies.

Wrapped with LangSmith @traceable so retrieval (rules + scores) is visible as its
own retriever span under the mini_explainer / meta_agent trace.
"""
from __future__ import annotations

import logging
from typing import Any

from langsmith import traceable

_log = logging.getLogger("nlsql.inline_instruction_retrieval")

_SCORE_THRESHOLD = 0.65
_TOP_K = 5


def _parse_connection_id(connection_id: Any) -> int:
    try:
        return int(connection_id) if connection_id and str(connection_id).strip() else 0
    except (TypeError, ValueError):
        return 0


@traceable(run_type="retriever", name="inline_feedback_instructions")
async def fetch_inline_instructions_traced(
    query: str,
    company_code: str,
    connection_id: Any,
) -> dict[str, Any]:
    """Semantic search in feedback_instruction_{company}. Output visible in LangSmith."""
    company = (company_code or "").strip()
    conn_id = _parse_connection_id(connection_id)
    search_query = (query or "").strip()

    if not company or not conn_id:
        return {
            "company_code": company,
            "connection_id": conn_id,
            "search_query": search_query,
            "score_threshold": _SCORE_THRESHOLD,
            "count": 0,
            "rules": [],
            "formatted_block": "",
            "skipped_reason": "missing_company_or_connection",
        }

    try:
        from nlsql.agent_core.kb_adapter import KBAdapter

        adapter = KBAdapter()
        results = await adapter.get_feedback_instructions(
            query=search_query,
            company_code=company,
            connection_id=conn_id,
            top_k=_TOP_K,
        )

        rules: list[dict[str, Any]] = []
        for row in results or []:
            text = (row.get("rule_text") or "").strip()
            score = float(row.get("score") or 0.0)
            if not text or score < _SCORE_THRESHOLD:
                continue
            rules.append({
                "rule_text": text,
                "score": round(score, 4),
                "sourceagent": row.get("sourceagent") or "",
                "always_apply": bool(row.get("always_apply", False)),
            })

        formatted_block = ""
        if rules:
            lines = "\n".join(f"- {r['rule_text']}" for r in rules)
            formatted_block = (
                f"\n\nApproved context rules (apply these when relevant):\n{lines}"
            )

        _log.info(
            "[inline_instructions] retrieved count=%d company=%s conn=%s query=%r",
            len(rules), company, conn_id, search_query[:80],
        )
        for idx, rule in enumerate(rules, start=1):
            _log.info(
                "[inline_instructions] rule[%d] score=%.3f text=%r",
                idx, rule["score"], rule["rule_text"][:120],
            )

        return {
            "company_code": company,
            "connection_id": conn_id,
            "search_query": search_query,
            "score_threshold": _SCORE_THRESHOLD,
            "count": len(rules),
            "rules": rules,
            "formatted_block": formatted_block,
            "skipped_reason": "",
        }
    except Exception as exc:  # noqa: BLE001
        _log.warning("[inline_instructions] retrieval failed: %s", exc)
        return {
            "company_code": company,
            "connection_id": conn_id,
            "search_query": search_query,
            "score_threshold": _SCORE_THRESHOLD,
            "count": 0,
            "rules": [],
            "formatted_block": "",
            "skipped_reason": f"error: {exc}",
        }


async def fetch_inline_instructions_block(
    query: str,
    company_code: str,
    connection_id: Any,
) -> str:
    """Best-effort formatted prompt block for inline non-data responses."""
    result = await fetch_inline_instructions_traced(query, company_code, connection_id)
    return str(result.get("formatted_block") or "")
