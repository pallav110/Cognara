import logging

from langchain_core.callbacks.manager import adispatch_custom_event

from nlsql.intent_csv_logger import append_intent_to_csv
from nlsql.intent_refresh import (
    build_user_visible_intent_plan,
    emit_intent_enriched,
    extract_structured_intent,
    log_intent_fields,
    merge_preserved_constraints,
)
from nlsql.state import NLSQLState

_log = logging.getLogger("nlsql.supervisor.phase1_breakdown")


async def phase1_breakdown_node(state: NLSQLState) -> dict:
    query = state.get("query") or ""
    existing_si = state.get("structured_intent") or {}
    pre_clarification = existing_si.get("pre_clarification", False)
    pre_clarification_answer = existing_si.get("clarification", "")
    is_refresh_pass = bool(state.get("intent_needs_refresh"))

    _log.info(
        "[phase1] pre_clarification=%s answer=%r refresh=%s",
        pre_clarification,
        pre_clarification_answer[:80] if pre_clarification_answer else "",
        is_refresh_pass,
    )

    if is_refresh_pass or pre_clarification:
        await adispatch_custom_event(
            "thought_segment_start",
            {
                "segment": "post_clarification",
                "phase_order": 0,
                "reset_phases": ["investigation", "sql_generation"],
            },
        )

    await adispatch_custom_event(
        "phase1_start",
        {"message": "Understanding your question..."},
    )

    si, session_goal, rationale_streamed = await extract_structured_intent(
        state, stream_rationale=True,
    )
    if is_refresh_pass:
        si = merge_preserved_constraints(existing_si, si)

    if pre_clarification and pre_clarification_answer:
        si["clarification"] = pre_clarification_answer
        si["pre_clarification"] = True
        _log.info("[phase1] incorporated mini_explainer clarification: %r", pre_clarification_answer[:80])

    existing_clarification = existing_si.get("clarification", "")
    if existing_clarification and not si.get("clarification"):
        si["clarification"] = existing_clarification
        if existing_si.get("pre_clarification"):
            si["pre_clarification"] = True

    source = "mini_explainer" if is_refresh_pass else "phase1_initial"
    if is_refresh_pass:
        append_intent_to_csv(
            query=query,
            structured_intent=si,
            session_goal=session_goal,
            follow_up_type=state.get("follow_up_type", ""),
            clarification_source=source,
            clarification=si.get("clarification", ""),
        )

    await emit_intent_enriched(
        si,
        session_goal,
        state.get("follow_up_type", "new"),
        source=source,
    )
    log_intent_fields(si, session_goal, state.get("follow_up_type", "new"), source=source)

    phase1_message = (
        ""
        if rationale_streamed
        else build_user_visible_intent_plan(si, session_goal)
    )
    await adispatch_custom_event(
        "phase1_complete",
        {
            "complexity": si.get("complexity"),
            "entities": si.get("key_entities", []),
            "message": phase1_message,
            "summary": phase1_message or "Understanding your question",
        },
    )
    return {
        "structured_intent":       si,
        "session_goal":            session_goal,
        "intent_needs_refresh":    False,
        "intent_refresh_complete": is_refresh_pass,
    }
