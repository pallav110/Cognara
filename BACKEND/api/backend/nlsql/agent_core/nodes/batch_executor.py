"""batch_executor — feedback_regenerate graph variant.

Runs an EXPLAIN against each candidate produced by sql_n_best_generator.
Soft gate only — failures are recorded on the candidate but do NOT prune it,
so the admin can see attempted SQL with the error reason in the queue.

The chat path's dynamic_executor runs full execution; here we only do a
dry-run because the queue UI never needs result rows for the candidates.
"""
import asyncio
import logging
import re
from typing import Any, Dict, List, Optional

from nlsql.agent_core.state import SQLAgentState
from nlsql.agent_core.reasoning import stream_reasoning
from nlsql.agent_core.tools import get_langchain_db

_log = logging.getLogger("nlsql.agent_core.nodes.batch_executor")

_EXPLAIN_TIMEOUT_S = 6


def _strip_trailing_limit(sql: str) -> str:
    return re.sub(r"\s*LIMIT\s+\d+\s*;?\s*$", "", sql, flags=re.IGNORECASE).rstrip(";").strip()


def _explain_statement(sql: str, dialect: str) -> str:
    base = _strip_trailing_limit(sql)
    if not base:
        return ""
    if dialect == "postgresql":
        return f"EXPLAIN {base}"
    return f"EXPLAIN {base}"


async def _try_explain(langchain_db: Any, sql: str, dialect: str) -> tuple[bool, Optional[str]]:
    if not langchain_db:
        return True, None  # skip silently when no live connection (e.g. unit env)
    stmt = _explain_statement(sql, dialect)
    if not stmt:
        return False, "empty SQL"

    def _run() -> None:
        langchain_db.run(stmt)

    try:
        await asyncio.wait_for(asyncio.to_thread(_run), timeout=_EXPLAIN_TIMEOUT_S)
        return True, None
    except asyncio.TimeoutError:
        return False, f"EXPLAIN timed out after {_EXPLAIN_TIMEOUT_S}s"
    except Exception as exc:  # noqa: BLE001 — captured for the queue UI
        return False, str(exc)[:500]


async def batch_executor_node(state: SQLAgentState) -> dict:
    candidates: List[Dict[str, Any]] = list(state.get("candidates") or [])
    if not candidates:
        return {"candidates": []}

    dialect = (state.get("sql_dialect") or state.get("db_type") or "mysql").lower()
    langchain_db = get_langchain_db(state.get("connection_id"))

    await stream_reasoning(
        "batch_executor",
        "batch_executor",
        f"Running EXPLAIN against {len(candidates)} candidate(s) to catch any obvious "
        "schema or syntax issues before scoring.",
    )

    async def _check(idx: int, cand: Dict[str, Any]) -> Dict[str, Any]:
        sql = (cand.get("sql") or "").strip()
        if not sql:
            cand["exec_ok"] = False
            cand["exec_error"] = "empty SQL"
            return cand
        ok, err = await _try_explain(langchain_db, sql, dialect)
        cand["exec_ok"] = bool(ok)
        if not ok and err:
            cand["exec_error"] = err
        elif "exec_error" in cand and ok:
            cand.pop("exec_error", None)
        _log.info("[batch_executor] cand=%d exec_ok=%s err=%s", idx, ok, (err or "")[:120])
        return cand

    enriched = await asyncio.gather(*[_check(i, c) for i, c in enumerate(candidates)])
    return {"candidates": list(enriched)}
