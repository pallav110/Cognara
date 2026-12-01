"""sql_n_best_generator — used by the feedback_regenerate graph variant.

Generates up to N (default 3) SQL candidates in a SINGLE LLM call, each with a
distinct strategy and rationale. Replaces sql_generator on the regen path.
The downstream batch_executor / batch_validator / sql_ranker nodes consume
state.candidates produced here.
"""
import json
import logging
import re
from typing import Any, Dict, List

from nlsql.agent_core.state import SQLAgentState
from nlsql.agent_core.prompts import N_BEST_SQL_PROMPT
from nlsql.agent_core.reasoning import stream_reasoning
from services.llm_provider import get_llm

_log = logging.getLogger("nlsql.agent_core.nodes.sql_n_best_generator")

_DEFAULT_N_BEST = 3
_FENCE_RE = re.compile(r"^```(?:json)?\s*|```\s*$", re.MULTILINE)


def _strip_fences(text: str) -> str:
    return _FENCE_RE.sub("", text).strip()


def _extract_json_object(text: str) -> Dict[str, Any]:
    """Extract the first balanced JSON object from a text blob, tolerant to wrapping prose."""
    text = _strip_fences(text or "")
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # Locate first '{' and find matching brace
    start = text.find("{")
    if start < 0:
        return {}
    depth = 0
    for i in range(start, len(text)):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                snippet = text[start:i + 1]
                try:
                    return json.loads(snippet)
                except json.JSONDecodeError:
                    return {}
    return {}


def _coerce_candidate(item: Any, fallback_strategy: str) -> Dict[str, Any]:
    if isinstance(item, dict):
        sql = str(item.get("sql") or "").strip()
        sql = _strip_fences(sql)
        if not sql:
            return {}
        return {
            "sql": sql.rstrip("; \t\n\r"),
            "strategy": str(item.get("strategy") or fallback_strategy).strip() or fallback_strategy,
            "rationale": str(item.get("rationale") or "").strip(),
        }
    if isinstance(item, str):
        sql = _strip_fences(item).strip().rstrip("; \t\n\r")
        if not sql:
            return {}
        return {"sql": sql, "strategy": fallback_strategy, "rationale": ""}
    return {}


def _dedupe_candidates(candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen: set[str] = set()
    out: List[Dict[str, Any]] = []
    for c in candidates:
        sql = (c.get("sql") or "").strip()
        if not sql:
            continue
        # Light canonicalization for duplicate detection
        key = re.sub(r"\s+", " ", sql.lower())
        if key in seen:
            continue
        seen.add(key)
        out.append(c)
    return out


async def sql_n_best_generator_node(state: SQLAgentState) -> dict:
    """Single LLM call → multiple SQL candidates. Populates state.candidates."""
    n_best = int(state.get("n_best") or _DEFAULT_N_BEST)
    n_best = max(1, min(n_best, 5))

    context = state.get("assembled_context", "") or (
        f"Query: {state.get('query', '')}\nDatabase: {state.get('db_type', '')}"
    )
    dialect = state.get("sql_dialect") or state.get("db_type") or "mysql"

    system_prompt = N_BEST_SQL_PROMPT.format(n_best=n_best, dialect=dialect)
    system_message = {"role": "system", "content": system_prompt}
    user_message = {"role": "user", "content": context}

    await stream_reasoning(
        "sql_n_best_generator",
        "sql_n_best_generator",
        f"Generating up to {n_best} corrected SQL candidates with distinct strategies for the feedback queue. "
        "Each candidate must avoid the failure mode in the FEEDBACK CONTEXT block and honor every mandatory KB rule.",
    )

    raw = ""
    candidates: List[Dict[str, Any]] = []
    try:
        response = await get_llm().ainvoke([system_message, user_message])
        raw = (getattr(response, "content", "") or "").strip()
        parsed = _extract_json_object(raw)
        items = parsed.get("candidates") if isinstance(parsed, dict) else None
        if isinstance(items, list):
            for idx, item in enumerate(items):
                cand = _coerce_candidate(item, fallback_strategy=f"strategy_{idx + 1}")
                if cand:
                    candidates.append(cand)
        candidates = _dedupe_candidates(candidates)[:n_best]
    except Exception as exc:  # noqa: BLE001 — captured into state for the queue UI
        _log.error("[sql_n_best_generator] LLM call failed: %s", exc, exc_info=True)
        candidates = []

    if not candidates:
        # Surface a single empty-shell candidate so the queue UI can render the
        # failure state cleanly rather than a blank box. Validation/ranker will
        # mark it invalid downstream.
        candidates = [
            {
                "sql": "",
                "strategy": "generation_failed",
                "rationale": "n-best generator returned no usable candidates. See regeneration_error for details.",
                "exec_ok": False,
                "validator_ok": False,
                "exec_error": "no candidates generated",
            }
        ]

    _log.info(
        "[sql_n_best_generator] Produced %d candidate(s); raw_len=%d",
        len(candidates), len(raw),
    )

    return {
        "candidates": candidates,
        # Mirror the first candidate's SQL into generated_sql so any code path that
        # still reads state.generated_sql (e.g. the validator's adherence checks)
        # has a sensible fallback.
        "generated_sql": (candidates[0].get("sql") or "") if candidates else "",
        "retry_count": state.get("retry_count", 0) + 1,
    }
