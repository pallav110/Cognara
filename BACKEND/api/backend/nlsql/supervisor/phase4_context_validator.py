"""phase4_context_validator.py — Context-plan compatibility validator.

3-way check: user_query → assembled_context → execution_plan

Decision values:
  proceed          — all good, move to phase5_sql_gen
  replan           — KB data gap, phase2 can re-fetch (routes to phase2_parallel)
  replan_planner   — plan conflicts with query/context, needs user clarification
                     (routes back to planner_node with clarification notes)
  interrupt        — user must resolve an ambiguity inline

Rules:
  - Empty sections are NOT gaps — planner returning nothing is valid
  - replan_planner is used when the plan itself is wrong, not when KB data is missing
  - MAX_REPLAN = 1 prevents infinite loops; after one reground, route to blocked/fallback
"""
import json
import logging
import re

from langchain_core.callbacks.manager import adispatch_custom_event
from nlsql.grounding_routing import (
    grounding_inputs_changed,
    needs_regrounding,
    reground_state_updates,
)
from nlsql.state import NLSQLState
from nlsql.intent_refresh import refresh_intent_after_clarification
from nlsql.prompts_v2 import CONTEXT_VALIDATOR_SYSTEM_PROMPT
from nlsql.supervisor.clarification import request_clarification
from nlsql.agent_core.memory import log_chat_history_debug
from services.llm_provider import get_llm_lite

_log = logging.getLogger("nlsql.supervisor.phase4_context_validator")

MAX_REPLAN = 1


def _maybe_reground_decision(
    state: NLSQLState,
    decision: str,
    gaps: list,
    gap_fill: str,
    uncovered: list,
) -> str:
    """Upgrade planner-only replan to regrounding when schema/tables are missing."""
    if decision != "replan":
        return decision
    if needs_regrounding(
        state,
        gaps=gaps,
        gap_fill=gap_fill,
        uncovered_steps=uncovered,
    ):
        _log.info(
            "[phase4] replan upgraded → replan_grounding (schema/table gap). "
            "gaps=%r gap_fill=%r",
            gaps[:2], gap_fill[:120],
        )
        return "replan_grounding"
    return decision


def _format_checklist(checklist: list) -> str:
    if not checklist:
        return "(no execution checklist)"
    lines = []
    for item in checklist:
        step      = item.get("step", "?")
        objective = item.get("objective", "")
        required  = item.get("required_context") or []
        sql_hint  = item.get("sql_hint", "")
        req_str   = "; ".join(required) if required else "no specific requirements"
        hint_str  = f" | SQL hint: {sql_hint}" if sql_hint else ""
        lines.append(f"  Step {step}: {objective}\n    Needs: {req_str}{hint_str}")
    return "\n".join(lines)


async def phase4_context_validator_node(state: NLSQLState) -> dict:
    replan_count = state.get("replan_count") or 0
    intent       = state.get("structured_intent") or {}
    schema       = state.get("schema_agent_result") or {}
    assembled    = state.get("assembled_context")
    investigation_plan  = state.get("investigation_plan") or {}
    execution_checklist = state.get("execution_checklist") or []
    merge_conflicts     = list(state.get("merge_conflicts") or [])
    query               = state.get("query", "")

    # An unproved join is never allowed to silently reach SQL generation.

    _log.info(
        "[phase4] ══ START ══ query=%r replan_count=%d checklist_steps=%d "
        "merge_conflicts=%d join_planning_failed=%s",
        query[:80], replan_count, len(execution_checklist),
        len(merge_conflicts), state.get("join_planning_failed"),
    )
    _log.info("[phase4] assembled_context type=%s", type(assembled).__name__)

    await adispatch_custom_event("phase4_start", {
        "message":         "Validating context...",
        "checklist_steps": len(execution_checklist),
        "replan_count":    replan_count,
        "merge_conflicts": len(merge_conflicts),
    })

    pending = state.get("phase4_pending_clarification")
    pending_is_join = (
        pending
        and (pending.get("context") or {}).get("reason") == "join_planning_failed"
    )

    # ── Guard: max replans reached ────────────────────────────────────────────
    if replan_count >= MAX_REPLAN and not pending_is_join:
        unresolved_grounding = needs_regrounding(state)
        unsafe = (
            unresolved_grounding
            or bool(state.get("join_planning_failed"))
            or state.get("commitment_status") in {"abstain", "clarify", "unproved_join"}
            or bool(merge_conflicts)
            or bool(pending)
        )
        if unsafe:
            from nlsql.supervisor.phase4_failure import (
                GAP_METRIC,
                GAP_REGROUND,
                classify_phase4_failure_lite,
            )

            available = list(state.get("available_tables") or [])
            if not available and isinstance(schema, dict):
                available = list(schema.keys())
            metric_candidates = []
            kb_metrics = (state.get("kb_agent_result") or {}).get("metrics") or []
            for m in kb_metrics:
                if isinstance(m, dict):
                    name = m.get("metric_name") or m.get("name") or m.get("rule_name")
                    if name:
                        metric_candidates.append(str(name))

            classified = await classify_phase4_failure_lite(
                query=query,
                gaps=list(state.get("context_gaps") or []),
                conflicts=merge_conflicts,
                grounded_tables=list(state.get("grounded_tables") or []),
                clarification_notes=list(state.get("planner_clarification_notes") or []),
                available_tables=available,
                readiness_blocking=list(state.get("kb_readiness_blocking") or []),
                metric_candidates=metric_candidates,
            )
            message = classified.get("user_message") or (
                "I found relevant schema, but I still cannot prove a safe query after "
                "the allowed clarification attempts. Please name the measure, breakdown, "
                "or relationship you want to use."
            )
            block_reason = classified.get("phase4_block_reason") or "unresolved_governed_context"
            _log.warning(
                "[phase4] replan cap reached; classified block reason=%s gap_class=%s",
                block_reason,
                classified.get("gap_class"),
            )
            print(
                "[PHASE4_GOVERNANCE] action=blocked "
                f"reason={block_reason} replan_count={replan_count} "
                f"commitment_status={state.get('commitment_status')} "
                f"join_planning_failed={bool(state.get('join_planning_failed'))} "
                f"force_reground={classified.get('force_reground')} "
                f"force_tables={classified.get('force_tables')}",
                flush=True,
            )

            # One last re-ground attempt if user-named tables were never grounded.
            if (
                classified.get("force_reground")
                and classified.get("force_tables")
                and not state.get("force_reground_attempted")
            ):
                await adispatch_custom_event("phase4_complete", {
                    "decision": "replan",
                    "reason": GAP_REGROUND,
                })
                return {
                    "context_gaps": list(state.get("context_gaps") or []),
                    "context_conflicts": merge_conflicts,
                    "context_decision": "replan",
                    "gap_fill_instructions": (
                        "Expand grounding to include tables named by the user: "
                        + ", ".join(classified.get("force_tables") or [])
                    ),
                    "force_grounding_tables": list(classified.get("force_tables") or []),
                    "force_reground_attempted": True,
                    "replan_count": replan_count,  # do not burn budget for forced expand
                    "phase4_block_reason": GAP_REGROUND,
                }

            if classified.get("gap_class") == GAP_METRIC and classified.get("metric_options"):
                opts = classified["metric_options"]
                question = (
                    classified.get("user_message")
                    or "Which measure should I use?"
                )
                if opts and "Options:" not in question:
                    question = f"{question} Choose one of: {', '.join(opts)}."
                await adispatch_custom_event("phase4_complete", {
                    "decision": "interrupt",
                    "reason": GAP_METRIC,
                })
                answer = await request_clarification(
                    question=question,
                    source="phase4_metric_definition",
                    context={
                        "metric_options": opts,
                        "query": query,
                        "db_session_id": state.get("db_session_id"),
                    },
                )
                clarification_pairs = list(state.get("clarification_pairs") or [])
                clarification_pairs.append({"question": question, "answer": str(answer)})
                notes = list(state.get("planner_clarification_notes") or [])
                notes.append(f"Questions asked: {question}\nUser answered: {answer}")
                return {
                    "context_decision": "replan_planner",
                    "planner_clarification_notes": notes,
                    "clarification_pairs": clarification_pairs,
                    "session_metric_binding": str(answer),
                    "phase4_block_reason": GAP_METRIC,
                    "plan_approved": False,
                    "replan_count": 0,
                }

            await adispatch_custom_event("phase4_complete", {
                "decision": "blocked",
                "reason": block_reason,
            })
            return {
                "context_gaps": list(state.get("context_gaps") or []),
                "context_conflicts": merge_conflicts,
                "context_decision": "blocked",
                "validation_passed": False,
                "validation_errors": [classified.get("code") or "UNRESOLVED_GOVERNED_CONTEXT"],
                "phase4_block_reason": block_reason,
                "kb_readiness_blocking": list(classified.get("blocking_reasons") or []),
            }

        await adispatch_custom_event("phase4_complete", {
            "decision": "proceed",
            "reason": "bounded_replan_complete",
        })
        return {
            "context_gaps": [],
            "context_conflicts": [],
            "context_decision": "proceed",
        }

    # ── Deterministic conflict gate: KB/graph issues detected by phase2 ───────
    if merge_conflicts and not pending:
        gap_fill = "Resolve these context conflicts: " + "; ".join(merge_conflicts)
        _log.info(
            "[phase4] %d merge_conflict(s) → replan (phase2). conflicts=%s",
            len(merge_conflicts), merge_conflicts,
        )
        await adispatch_custom_event("phase4_complete", {
            "decision":  "replan",
            "conflicts": len(merge_conflicts),
        })
        return {
            "context_gaps":          [],
            "context_conflicts":     merge_conflicts,
            "context_decision":      "replan",
            "gap_fill_instructions": gap_fill,
            "replan_count":          replan_count + 1,
        }

    if state.get("join_planning_failed") and not pending:
        tables = list(state.get("grounded_tables") or [])
        if replan_count >= MAX_REPLAN:
            _log.warning(
                "[phase4] unproved join after reground attempt → blocked (fallback eligible)"
            )
            print(
                "[PHASE4_GOVERNANCE] action=blocked "
                f"reason=unproved_join_after_reground replan_count={replan_count} "
                f"tables={len(tables)}",
                flush=True,
            )
            await adispatch_custom_event("phase4_complete", {
                "decision": "blocked",
                "reason": "unproved_join_after_reground",
            })
            return {
                "context_gaps": ["No approved join path for the selected tables."],
                "context_conflicts": [],
                "context_decision": "blocked",
                "validation_passed": False,
                "validation_errors": ["UNRESOLVED_GOVERNED_CONTEXT"],
            }

        _log.info(
            "[phase4] unproved join → replan_grounding (replan_count=%d tables=%s)",
            replan_count, tables,
        )
        print(
            "[PHASE4_GOVERNANCE] action=replan_grounding "
            f"reason=unproved_join tables={len(tables)}",
            flush=True,
        )
        await adispatch_custom_event("phase4_complete", {
            "decision": "replan_grounding",
            "reason": "unproved_join",
        })
        result = {
            "context_gaps": ["No approved join path for the selected tables."],
            "context_conflicts": [],
            "context_decision": "replan_grounding",
            "gap_fill_instructions": (
                "Ground tables with an approved join path for: "
                + ", ".join(tables)
            ),
            "replan_count": replan_count + 1,
            "plan_approved": False,
        }
        result.update(reground_state_updates(
            state,
            gap_fill=result["gap_fill_instructions"],
            extra_notes=list((state.get("structured_intent") or {}).get("key_entities") or []),
        ))
        return result

    # ── Fast proceed: simple query with schema, no checklist ─────────────────
    complexity = intent.get("complexity", "simple")
    if complexity == "simple" and schema and state.get("grounded_tables") and not execution_checklist:
        _log.info(
            "[phase4] fast-proceed: simple query schema_tables=%s grounded=%s",
            list(schema.keys()), state.get("grounded_tables"),
        )
        await adispatch_custom_event("phase4_complete", {"decision": "proceed_fast"})
        return {"context_gaps": [], "context_conflicts": [], "context_decision": "proceed"}

    # ── Two-pass clarification: handle pending interrupt before LLM ─────────────
    # On LangGraph resume, the node re-runs from the top. If we called interrupt()
    # inline after the LLM, the LLM would fire again (non-deterministically returning
    # "proceed") and the answer would never be processed. Instead, when the LLM decides
    # replan_planner, we store the question in state and return without interrupting.
    # The graph routes back here; this pass skips the LLM and calls interrupt() directly.
    if pending:
        question = pending.get("question", "Please clarify what you are looking for.")
        _log.info("[phase4] resuming pending clarification: question=%r", question[:120])
        log_chat_history_debug(
            state.get("db_session_id") or 0,
            "Clarification required",
            {
                "query": query,
                "clarification_question": question,
                "session_id": state.get("db_session_id"),
                "conversation_id": f"sess_{state.get('db_session_id')}",
                "state_id": id(state),
            },
        )
        answer = await request_clarification(
            question=question,
            source="phase4_context_validator",
            context={
                **(pending.get("context", {}) or {}),
                "query": query,
                "db_session_id": state.get("db_session_id"),
            },
        )
        _log.info("[phase4] pending clarification answered=%r", str(answer)[:120])

        existing_notes = list(state.get("planner_clarification_notes") or [])
        clarification_pairs = list(state.get("clarification_pairs") or [])
        clarification_pairs.append({
            "question": question,
            "answer": str(answer),
        })
        qa_note = f"Questions asked: {question}\nUser answered: {answer}"
        updated_notes = existing_notes + [qa_note]

        si = dict(state.get("structured_intent") or {})
        refresh_state = {
            **state,
            "planner_clarification_notes": updated_notes,
        }
        intent_update = await refresh_intent_after_clarification(
            refresh_state,
            "phase4_context_validator",
            new_clarification=str(answer),
        )

        await adispatch_custom_event("phase4_complete", {
            "decision":             "replan_planner",
            "clarification_answer": str(answer)[:80],
        })
        pending_context = pending.get("context") or {}
        is_join_clarification = pending_context.get("reason") == "join_planning_failed"
        next_replan_count = replan_count if is_join_clarification else replan_count + 1
        _log.info(
            "[phase4] ══ COMPLETE ══ pending clarification resolved → planner. "
            "updated clarification_notes count=%d join_clarification=%s replan_count %d→%d",
            len(updated_notes), is_join_clarification, replan_count, next_replan_count,
        )
        refreshed_intent = intent_update.get("structured_intent", si)
        reground = grounding_inputs_changed(si, refreshed_intent)
        decision = "replan_grounding" if reground else "replan_planner"
        _log.info(
            "[phase4] clarification changed_grounding_inputs=%s → %s",
            reground, decision,
        )
        result = {
            "context_gaps":                 [],
            "context_conflicts":            [],
            "gap_fill_instructions":        "",
            "context_decision":             decision,
            "planner_clarification_notes":  updated_notes,
            "phase4_pending_clarification": None,
            "clarification_pairs":          clarification_pairs,
            "structured_intent":            refreshed_intent,
            "session_goal":                 intent_update.get("session_goal", state.get("session_goal", "")),
            "plan_approved":                False,
            "replan_count":                 next_replan_count,
        }
        if reground:
            result.update(reground_state_updates(
                {**state, "structured_intent": refreshed_intent},
            ))
        return result

    # ── LLM 3-way check: user_query → context → plan ─────────────────────────
    _log.info(
        "[phase4] LLM check: complexity=%s checklist_steps=%d investigation_plan_keys=%s",
        complexity, len(execution_checklist), list(investigation_plan.keys()),
    )

    # Section 2: technical plan from planner node (investigation_plan + execution_checklist)
    technical_plan = {
        "investigation_plan":  investigation_plan,
        "execution_checklist": execution_checklist,
    }

    # Section 3: assembled_context as full priority JSON (dict) or raw string (legacy)
    if isinstance(assembled, dict):
        assembled_json_str = json.dumps(assembled, indent=2, default=str)
    else:
        assembled_json_str = str(assembled or "")

    clarification_notes = list(state.get("planner_clarification_notes") or [])
    clarification_pairs = list(state.get("clarification_pairs") or [])
    all_clarifications = list(clarification_notes)
    for pair in clarification_pairs:
        if isinstance(pair, dict) and pair.get("question") and pair.get("answer"):
            formatted = f"Question: {pair['question']} | User Answer: {pair['answer']}"
            if formatted not in all_clarifications:
                all_clarifications.append(formatted)

    clarification_block = ""
    if all_clarifications:
        notes_str = "\n".join(f"  - {n}" for n in all_clarifications)
        clarification_block = (
            f"\nUSER CLARIFICATIONS (already resolved by user — treat these as authoritative decisions, "
            f"do NOT flag them as gaps or conflicts):\n{notes_str}\n"
        )

    user_msg = (
        f"USER QUERY:\n{query}\n"
        f"{clarification_block}\n"
        f"TECHNICAL PLAN (from planner node):\n"
        f"{json.dumps(technical_plan, indent=2, default=str)}\n\n"
        f"ASSEMBLED CONTEXT (priority JSON):\n"
        f"{assembled_json_str}\n\n"
        f"Check: does the assembled context fully support the technical plan for this query? "
        f"Does the plan align with what the user asked? "
        f"Remember: empty sections are NOT gaps. "
        f"If the user has already clarified a decision above, respect it — do not re-raise it as a gap."
    )

    _log.debug("[phase4] LLM user_msg length=%d", len(user_msg))

    gaps: list         = []
    conflicts: list    = []
    uncovered: list    = []
    decision           = "proceed"
    gap_fill           = ""
    clarification_q    = ""

    try:
        llm      = get_llm_lite()
        response = await llm.ainvoke([
            {"role": "system", "content": CONTEXT_VALIDATOR_SYSTEM_PROMPT},
            {"role": "user",   "content": user_msg},
        ])
        content = getattr(response, "content", "") or ""
        _log.info("[phase4] LLM raw response (%d chars): %s", len(content), content[:500])

        clean = re.sub(r"```[a-z]*", "", content).strip().strip("`")
        data  = json.loads(clean)

        gaps           = data.get("gaps", [])           or []
        conflicts      = data.get("conflicts", [])      or []
        uncovered      = data.get("uncovered_steps", []) or []
        decision       = data.get("decision", "proceed") or "proceed"
        gap_fill       = data.get("gap_fill_instructions", "") or ""
        clarification_q = data.get("clarification_question", "") or ""

        _log.info(
            "[phase4] LLM decision=%s gaps=%d conflicts=%d uncovered_steps=%s "
            "gap_fill=%r clarification_q=%r reasoning=%r",
            decision, len(gaps), len(conflicts), uncovered,
            gap_fill[:80], clarification_q[:80],
            (data.get("reasoning") or "")[:100],
        )

    except Exception as exc:
        _log.warning(
            "[phase4] LLM check failed: %s",
            exc, exc_info=True,
        )
        if (
            not schema
            or not state.get("grounded_tables")
            or state.get("join_planning_failed")
            or state.get("commitment_status") in {"abstain", "clarify", "unproved_join"}
        ):
            return {
                "context_gaps": ["Context validation was unavailable."],
                "context_conflicts": merge_conflicts,
                "context_decision": "blocked",
                "final_response": (
                    "I could not verify a safe analytical plan for this question. "
                    "Please clarify the measure or breakdown and try again."
                ),
                "validation_passed": False,
                "validation_errors": ["CONTEXT_VALIDATION_UNAVAILABLE"],
            }

    # ── Handle replan_planner: store question, return pending — interrupt handled on next pass ──
    if decision == "replan_planner":
        question = clarification_q or (
            "The plan doesn't fully align with your query. "
            "Could you clarify what you're looking for?"
        )
        _log.info(
            "[phase4] replan_planner: storing question for two-pass clarification. "
            "question=%r conflicts=%s", question, conflicts,
        )
        await adispatch_custom_event("phase4_complete", {
            "decision":  "phase4_clarification_pending",
            "conflicts": len(conflicts),
        })
        log_chat_history_debug(
            state.get("db_session_id") or 0,
            "Early return detected",
            {
                "location": "nlsql.supervisor.phase4_context_validator",
                "reason": "stored pending clarification for second-pass interrupt",
                "query": query,
                "clarification_question": question,
                "session_id": state.get("db_session_id"),
                "conversation_id": f"sess_{state.get('db_session_id')}",
            },
        )
        return {
            "context_gaps":                 gaps,
            "context_conflicts":            conflicts,
            "context_decision":             "phase4_clarification_pending",
            "gap_fill_instructions":        gap_fill,
            "phase4_pending_clarification": {
                "question": question,
                "context":  {"gaps": gaps, "conflicts": conflicts},
            },
            "plan_approved": False,
        }

    # ── Handle interrupt: inline user clarification ────────────────────────────
    if decision == "interrupt" and clarification_q:
        _log.info("[phase4] interrupt: asking user. question=%r", clarification_q)
        log_chat_history_debug(
            state.get("db_session_id") or 0,
            "Clarification required",
            {
                "query": query,
                "clarification_question": clarification_q,
                "session_id": state.get("db_session_id"),
                "conversation_id": f"sess_{state.get('db_session_id')}",
                "state_id": id(state),
            },
        )
        answer = await request_clarification(
            question=clarification_q,
            source="phase4_context_validator",
            context={
                "gaps": gaps,
                "conflicts": conflicts,
                "query": query,
                "db_session_id": state.get("db_session_id"),
            },
        )
        _log.info("[phase4] interrupt answer=%r", str(answer)[:120])
        clarification_pairs = list(state.get("clarification_pairs") or [])
        clarification_pairs.append({
            "question": clarification_q,
            "answer": str(answer),
        })

        intent_update = await refresh_intent_after_clarification(
            state,
            "phase4_interrupt",
            new_clarification=str(answer),
        )

        await adispatch_custom_event("phase4_complete", {
            "decision": "proceed_after_clarification",
        })
        _log.info("[phase4] ══ COMPLETE ══ proceed after inline clarification")
        return {
            "context_gaps":       gaps,
            "context_conflicts":  conflicts,
            "context_decision":   "proceed",
            "clarification_pairs": clarification_pairs,
            "structured_intent":  intent_update.get("structured_intent", state.get("structured_intent")),
            "session_goal":       intent_update.get("session_goal", state.get("session_goal", "")),
        }

    # ── Handle replan (KB data gap → planner, schema gap → grounding) ───────
    decision = _maybe_reground_decision(state, decision, gaps, gap_fill, uncovered)
    new_replan_count = replan_count + (1 if decision in {"replan", "replan_grounding"} else 0)

    await adispatch_custom_event("phase4_complete", {
        "decision":           decision,
        "gaps":               len(gaps),
        "conflicts":          len(conflicts),
        "uncovered_steps":    uncovered,
        "checklist_coverage": f"{len(execution_checklist) - len(uncovered)}/{len(execution_checklist)}",
        "replan_count":       new_replan_count,
    })
    _log.info(
        "[phase4] ══ COMPLETE ══ decision=%s gaps=%d conflicts=%d "
        "uncovered=%s replan_count=%d",
        decision, len(gaps), len(conflicts), uncovered, new_replan_count,
    )

    result = {
        "context_gaps":          gaps,
        "context_conflicts":     conflicts,
        "context_decision":      decision,
        "gap_fill_instructions": gap_fill,
        "replan_count":          new_replan_count,
    }
    if decision == "replan_grounding":
        result.update(reground_state_updates(state, gap_fill=gap_fill))
    return result
