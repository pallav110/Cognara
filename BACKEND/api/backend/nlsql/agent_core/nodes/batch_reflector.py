"""batch_reflector — feedback_regenerate graph variant.

For each candidate that failed batch_executor (exec_ok=False with an exec_error),
attempt a single LLM repair pass. Updates the candidate's SQL and re-runs the
EXPLAIN check inline. Skips candidates that already passed.

This keeps the regen budget bounded (one repair per failing candidate, no loop).
"""
import asyncio
import logging
import re
from typing import Any, Dict, List

from nlsql.agent_core.state import SQLAgentState
from nlsql.agent_core.reasoning import stream_reasoning
from nlsql.agent_core.tools import get_langchain_db
from nlsql.agent_core.nodes.batch_executor import _try_explain
from services.llm_provider import get_llm

_log = logging.getLogger("nlsql.agent_core.nodes.batch_reflector")

_FENCE_RE = re.compile(r"^```(?:sql)?\s*|\s*```\s*$", re.MULTILINE)

_REPAIR_SYSTEM = """You are a SQL repair assistant. You will receive:
- The user's question (NL)
- Original SQL produced by another assistant that failed an EXPLAIN check
- The exact error message from the database
- The assembled context (schema, mandatory filters, business rules)

TASK: Produce a single corrected SQL statement that fixes the error while preserving intent and honoring all KB rules.

OUTPUT: Return ONLY the corrected SQL. No prose, no markdown fences, no commentary."""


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
            {"role": "system", "content": _REPAIR_SYSTEM},
            {"role": "user", "content": user_msg},
        ])
        repaired = _strip_fences(getattr(response, "content", "") or "")
        return repaired
    except Exception as exc:  # noqa: BLE001
        _log.warning("[batch_reflector] LLM repair failed: %s", exc)
        return ""


async def batch_reflector_node(state: SQLAgentState) -> dict:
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
    context = state.get("assembled_context", "") or ""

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
