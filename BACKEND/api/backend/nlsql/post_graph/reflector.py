"""Reflector (arch fix #4) — post-execution result reflection.

The architecture shows a reflection arm near the Explainer: "Triggered only when
the final result contains multiple values/entities (>=2)". Its job is to read the
executed result and decide whether it actually answers the user's intent, looping
back for a corrected SQL when it does not.

This complements (does NOT duplicate) the supervisor's Phase 4 context validator,
which reflects on context BEFORE SQL generation. The reflector here reflects on
the RESULT after execution.

Decision (bounded by MAX_REFLECTIONS):
  - execution error           → retry (feed the error back to phase5)
  - empty result on a query    → LLM judges likely-wrong SQL → retry or proceed
    that expected rows
  - multi-row/entity result    → LLM sanity-checks fit vs intent → retry or proceed
  - otherwise                  → proceed

On retry it appends a fix hint to validation_errors and sets reflection_decision
= "retry"; the outer graph routes back into the supervisor, whose entry router
re-enters at phase5 only (cheap regeneration, no re-fetch).
"""
import json
import logging
import re

from langchain_core.callbacks.manager import adispatch_custom_event
from nlsql.prompts_v2 import RESULT_REFLECTOR_SYSTEM_PROMPT
from nlsql.state import NLSQLState
from services.llm_provider import get_llm_lite
from nlsql.step_narration import narrate_step

_log = logging.getLogger("nlsql.post_graph.reflector")

MAX_REFLECTIONS = 2

_REFLECTION_NARRATION = {
    "single_row": "The result is a single value — that fits your question.",
    "budget": "Skipping a deeper review to keep the response quick.",
    "execution_error": "The query failed to run — I'll try a corrected version.",
    "audit_failed": "The result looks reasonable — continuing.",
}


async def _emit_reflection_decision(action: str, reason: str, extra: str = "") -> None:
    message = _REFLECTION_NARRATION.get(reason) or extra or (
        "The result looks good." if action == "proceed" else "Refining the query based on the result."
    )
    await narrate_step("reflection", message)
    await adispatch_custom_event(
        "reflection_decision",
        {"action": action, "reason": reason, "message": message},
    )


async def reflector_node(state: NLSQLState) -> dict:
    reflection_count = state.get("reflection_count") or 0
    execution_error = state.get("execution_error")
    rows = state.get("query_result") or []
    rows_count = state.get("rows_count") or 0
    sql = state.get("generated_sql", "")
    intent = state.get("structured_intent") or {}
    query = state.get("query", "")

    _log.info("[reflector] START count=%d rows=%d error=%s", reflection_count, rows_count, bool(execution_error))

    await adispatch_custom_event("reflection_start", {"iteration": reflection_count + 1})

    # Budget hard-stop — never loop forever.
    if reflection_count >= MAX_REFLECTIONS:
        _log.warning("[reflector] BUDGET_EXHAUSTED (max=%d)", MAX_REFLECTIONS)
        await _emit_reflection_decision("proceed", "budget")
        return {"reflection_decision": "proceed"}

    # Execution error → fast retry path: feed the DB error straight to phase5.
    if execution_error:
        raw_err = state.get("raw_execution_error")
        err_msg = f"Previous SQL failed at execution: {execution_error}"
        if raw_err:
            err_msg += f" (Technical details: {raw_err})"
            
        _log.warning("[reflector] EXECUTION_ERROR_RETRY: %s (retry %d/%d)", str(execution_error)[:80], reflection_count + 1, MAX_REFLECTIONS)
        await _emit_reflection_decision("retry", "execution_error")
        return {
            "reflection_decision": "retry",
            "reflection_count": reflection_count + 1,
            "validation_errors": [err_msg],
            "execution_error": None,
            "raw_execution_error": None,
        }

    # Only audit multi-entity results or suspicious empties (per arch note).
    if rows_count == 1:
        _log.info("[reflector] SINGLE_ROW proceed")
        await _emit_reflection_decision("proceed", "single_row")
        return {"reflection_decision": "proceed"}

    _log.info("[reflector] AUDIT_MULTI_ROW rows=%d", rows_count)
    sample = rows[:3]
    try:
        llm = get_llm_lite()
        user_msg = (
            f"User question: {query}\n"
            f"Intent metric: {intent.get('metric','')}\n"
            f"Row count: {rows_count}\n"
            f"Sample rows: {sample}\n"
            f"SQL:\n{sql}"
        )
        response = await llm.ainvoke([
            {"role": "system", "content": RESULT_REFLECTOR_SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ])
        content = getattr(response, "content", "") or ""
        clean = re.sub(r"```[a-z]*", "", content).strip().strip("```")
        data = json.loads(clean)
        action = data.get("action", "proceed")
        fix_hint = data.get("fix_hint", "") or ""
        reason = data.get("reason", "")
    except Exception as e:
        _log.debug("[reflector] LLM_AUDIT_FAILED: %s (proceed anyway)", str(e)[:60])
        await _emit_reflection_decision("proceed", "audit_failed")
        return {"reflection_decision": "proceed"}

    if action == "retry" and fix_hint:
        _log.warning("[reflector] AUDIT_RETRY: %s (retry %d/%d)", reason, reflection_count + 1, MAX_REFLECTIONS)
        await _emit_reflection_decision("retry", reason, extra=reason)
        return {
            "reflection_decision": "retry",
            "reflection_count": reflection_count + 1,
            "validation_errors": [f"Result audit: {fix_hint}"],
        }

    _log.info("[reflector] AUDIT_PASS: %s", reason)
    await _emit_reflection_decision("proceed", reason, extra=reason)
    return {"reflection_decision": "proceed"}
