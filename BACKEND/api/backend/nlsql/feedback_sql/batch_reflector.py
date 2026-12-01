"""batch_reflector — feedback_regenerate graph variant inside nlsql.

For each candidate that failed batch_executor (exec_ok=False with an exec_error),
attempt a single LLM repair pass. Updates the candidate's SQL and re-runs the
EXPLAIN check inline. Skips candidates that already passed.

This keeps the regen budget bounded (one repair per failing candidate, no loop).
"""
import asyncio
import json
import logging
import re
from typing import Any, Dict, List

from nlsql.prompts_v2 import SQL_REPAIR_SYSTEM_PROMPT
from nlsql.state import NLSQLState
from nlsql.agent_core.reasoning import stream_reasoning
from nlsql.agent_core.tools import get_langchain_db
from nlsql.feedback_sql.batch_executor import _try_explain
from services.llm_provider import get_llm

_log = logging.getLogger("nlsql.feedback_sql.batch_reflector")

_FENCE_RE = re.compile(r"^```(?:sql)?\s*|\s*```\s*$", re.MULTILINE)


def _strip_fences(text: str) -> str:
    text = (text or "").strip()
    text = _FENCE_RE.sub("", text).strip()
    return text.rstrip(";").strip()


async def _repair_candidate(query: str, sql: str, error: str, context: str) -> str:
    user_msg = (
        f"User question:\n{query}\n\n"
        f"Original SQL (failed):\n{sql}\n\n"
        f"Database error:\n{error}\n\n"
        f"Assembled context:\n{context}"
    )
    try:
        response = await get_llm().ainvoke([
            {"role": "system", "content": SQL_REPAIR_SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ])
        repaired = _strip_fences(getattr(response, "content", "") or "")
        return repaired
    except Exception as exc:
        _log.warning("[batch_reflector] LLM repair failed: %s", exc)
        return ""


async def batch_reflector_node(state: NLSQLState) -> dict:
    candidates: List[Dict[str, Any]] = list(state.get("candidates") or [])
    if not candidates:
        return {"candidates": []}

    failing = [(i, c) for i, c in enumerate(candidates) if c.get("exec_ok") is False and (c.get("sql") or "").strip()]
    if not failing:
        return {"candidates": candidates}

    await stream_reasoning(
        "batch_reflector",
        "batch_reflector",
        f"Attempting one-shot LLM repair on {len(failing)} candidate(s) that failed EXPLAIN.",
    )

    dialect = (state.get("sql_dialect") or state.get("db_type") or "mysql").lower()
    langchain_db = get_langchain_db(state.get("connection_id"))
    query = state.get("query", "")
    
    context_val = state.get("assembled_context", "") or ""
    if isinstance(context_val, dict):
        context = json.dumps(context_val, indent=2, default=str)
    else:
        context = str(context_val)

    async def _repair(idx: int, cand: Dict[str, Any]) -> Dict[str, Any]:
        original_sql = cand.get("sql", "")
        error = cand.get("exec_error", "")
        repaired = await _repair_candidate(query, original_sql, error, context)
        if not repaired or repaired.strip().lower() == original_sql.strip().lower():
            cand["repaired"] = False
            return cand
        ok, new_err = await _try_explain(langchain_db, repaired, dialect)
        cand["sql"] = repaired
        cand["repaired"] = True
        cand["exec_ok"] = bool(ok)
        if ok:
            cand.pop("exec_error", None)
        else:
            cand["exec_error"] = new_err or "still failing after repair"
        _log.info("[batch_reflector] cand=%d repaired=%s exec_ok=%s", idx, True, ok)
        return cand

    repaired = await asyncio.gather(*[_repair(i, c) for i, c in failing])
    repaired_by_idx = {idx: c for (idx, _), c in zip(failing, repaired)}
    out = [repaired_by_idx.get(i, candidates[i]) for i in range(len(candidates))]
    return {"candidates": out}
