import logging
from langgraph.graph import StateGraph, START, END
from nlsql.state import NLSQLState
from nlsql.supervisor.feedback_node import feedback_node
from nlsql.supervisor.grounding_node import grounding_node
from nlsql.supervisor.feedback_table_match_node import feedback_table_match_node
from nlsql.supervisor.conflict_interrupt import conflict_interrupt_node
from nlsql.supervisor.stale_interrupt import stale_interrupt_node
from nlsql.supervisor.dual_interrupt import dual_interrupt_node
from nlsql.supervisor.planner import planner_node
from nlsql.supervisor.phase3_assembler import phase3_assembler_node
from nlsql.supervisor.phase4_context_validator import phase4_context_validator_node
from nlsql.supervisor.phase5_sql_gen import phase5_sql_gen_node
from nlsql.supervisor.group_hop_planner import group_hop_planner_node
from nlsql.fallback.trigger import should_trigger_simple_nlsql_fallback
from nlsql.group_grounding import route_group_after_grounding

_log = logging.getLogger("nlsql.supervisor.graph")

MAX_REPLAN = 2
MAX_SQL_RETRIES = 3


def _route_supervisor_entry(state: NLSQLState) -> str:
    """Entry router (arch fix #11).

    phase1_breakdown now runs in the outer graph before mini_explainer.
    When the outer graph re-enters the supervisor for a SQL-only fix — i.e. the
    validator failed or the reflector requested a retry, and we already have a
    generated_sql plus assembled context — skip knowledge-gathering and regenerate
    SQL directly at phase5. Full pipeline starts at feedback for new queries.
    """
    has_context = bool(state.get("assembled_context"))
    has_sql = bool(state.get("generated_sql"))
    pending_errors = bool(state.get("validation_errors"))
    retry = state.get("sql_retry_count") or 0
    if has_context and has_sql and pending_errors and retry < MAX_SQL_RETRIES:
        _log.info("[supervisor] cheap re-entry → phase5 (retry=%d)", retry)
        return "phase5_sql_gen"
    return "feedback"


def _route_after_feedback(state: NLSQLState) -> str:
    """After feedback_node: early_sql set → skip to validator, else → grounding."""
    if state.get("early_sql"):
        _log.info("[supervisor] feedback early-exit → validator (decision=%s)", state.get("feedback_decision"))
        return "validator"

    if state.get("feedback_context"):
        _log.info("[supervisor] feedback_context present (no early_sql) → proceeding to grounding")
    return "grounding"


def _route_after_grounding(state: NLSQLState) -> str:
    """After grounding: interrupt on conflict/stale/dual, else planner or group hop.

    A committed table set is fail-open: leftover slots or catalog re-tag
    misses must not END the graph. Only an empty table set may stop.
    """
    if should_trigger_simple_nlsql_fallback(state):
        grounding_failure = state.get("grounding_failure") or {}
        _log.info(
            "[supervisor] grounding failure eligible for simple-nlsql fallback → END "
            "(code=%s commitment=%s kb_down=%s grounded=%d)",
            grounding_failure.get("code"),
            state.get("commitment_status"),
            state.get("kb_embedding_unavailable"),
            len(state.get("grounded_tables") or []),
        )
        return "end"

    grounding_failure = state.get("grounding_failure") or {}
    grounded_tables = state.get("grounded_tables") or []
    if not grounded_tables and grounding_failure.get("retryable"):
        _log.info(
            "[supervisor] retryable grounding failure=%s → END",
            grounding_failure.get("code"),
        )
        return "end"
    if state.get("bypass_interrupts"):
        if state.get("grounding_dual_candidates"):
            _log.info("[supervisor] bypass_interrupts + dual → dual_interrupt")
            return "dual_interrupt"
        group_route = route_group_after_grounding(state)
        if group_route is not None:
            _log.info(
                "[supervisor] group post-ground (bypass) route=%s grounded_connection_ids=%s",
                group_route,
                state.get("grounded_connection_ids"),
            )
            return group_route
        return "planner"
    if state.get("grounding_conflict"):
        _log.info("[supervisor] grounding conflict → conflict_interrupt")
        return "conflict_interrupt"
    if state.get("stale_hint"):
        _log.info("[supervisor] stale hint → stale_interrupt")
        return "stale_interrupt"
    if state.get("grounding_dual_candidates") or state.get("dual_path_results"):
        _log.info("[supervisor] dual candidates/results → dual_interrupt")
        return "dual_interrupt"

    group_route = route_group_after_grounding(state)
    if group_route is not None:
        _log.info(
            "[supervisor] group post-ground route=%s mode=%s grounded_connection_ids=%s blocked=%s",
            group_route,
            state.get("group_execution_mode"),
            state.get("grounded_connection_ids"),
            (state.get("group_join_blocked") or {}).get("code"),
        )
        return group_route
    return "planner"


def _route_after_conflict(state: NLSQLState) -> str:
    """Stop after a terminal miss or non-retryable interrupt; otherwise re-ground."""
    from nlsql.supervisor.conflict_interrupt import TERMINAL_INTERRUPT_CODES

    failure = state.get("grounding_failure") or {}
    code = str(failure.get("code") or "")
    if code in TERMINAL_INTERRUPT_CODES:
        _log.info("[supervisor] terminal conflict failure=%s → END", code)
        return "end"
    if (state.get("final_response") or "").strip() and not (state.get("generated_sql") or "").strip():
        return "end"
    return "grounding"


def _route_after_dual(state: NLSQLState) -> str:
    """After dual_interrupt: resolved → END; results pending → loop; else re-ground."""
    if state.get("dual_path_resolved"):
        _log.info("[supervisor] dual_path_resolved → END (sql+rows already set)")
        return "end"
    if state.get("dual_path_results"):
        _log.info("[supervisor] dual_path_results ready → dual_interrupt (ask user)")
        return "dual_interrupt"
    _log.info("[supervisor] dual hints written → grounding re-run")
    return "grounding"



def _route_after_planner(state: NLSQLState) -> str:
    """After planner: reground, loop back on corrections, or proceed to phase3."""
    if state.get("planner_pending_preview") or state.get("planner_pending_clarification"):
        _log.info("[supervisor] _route_after_planner: pending preview/clarification → planner")
        return "planner"
    if state.get("context_decision") == "replan_grounding":
        _log.info("[supervisor] _route_after_planner: replan_grounding → grounding")
        return "grounding"
    if state.get("plan_approved"):
        if state.get("feedback_context"):
            _log.info("[supervisor] _route_after_planner: plan_approved (feedback context) → phase3_assembler")
        return "phase3_assembler"
    _log.info("[supervisor] _route_after_planner: plan NOT approved → looping planner")
    return "planner"


def _route_after_phase4(state: NLSQLState) -> str:
    decision     = state.get("context_decision", "proceed")
    replan_count = state.get("replan_count") or 0
    join_failed  = state.get("join_planning_failed")
    _log.info(
        "[supervisor] _route_after_phase4: decision=%s replan_count=%d join_planning_failed=%s",
        decision, replan_count, join_failed,
    )
    # replan_planner: plan conflicts with query/context — user already clarified,
    # send back to planner_node which re-runs with updated clarification_notes.
    # Bounded by replan_count just like the "replan" branch to prevent runaway cycles.
    if decision == "replan_planner" and replan_count <= MAX_REPLAN:
        _log.info("[supervisor] replan_planner → planner (replan_count=%d)", replan_count)
        return "planner"
    if decision == "replan_planner" and replan_count > MAX_REPLAN:
        _log.warning(
            "[supervisor] replan_planner cap exceeded (replan_count=%d > MAX_REPLAN=%d) "
            "join_planning_failed=%s → ending without SQL",
            replan_count, MAX_REPLAN, join_failed,
        )
        return END
    if decision == "replan_grounding":
        _log.info("[supervisor] clarified metric/entities → grounding")
        return "grounding"
    if decision == "phase4_clarification_pending":
        _log.info("[supervisor] phase4_clarification_pending → phase4 (interrupt pass)")
        return "phase4_context_validator"
    if decision == "blocked":
        _log.warning("[supervisor] governed context unresolved → END without SQL")
        return END
    if join_failed:
        _log.warning("[supervisor] join planning failed → END without SQL")
        return END
    # replan: KB data gap — send back to planner with gap_fill_instructions.
    # phase4 increments replan_count before returning; its own top guard blocks
    # unsafe unresolved context once the bounded retry budget is exhausted.
    if decision == "replan" and replan_count <= MAX_REPLAN:
        _log.info("[supervisor] replan → planner (replan_count=%d)", replan_count)
        return "planner"
    if state.get("feedback_context"):
        _log.info("[supervisor] feedback_context present → phase5_sql_gen")
    else:
        _log.info("[supervisor] proceeding → phase5_sql_gen")
    return "phase5_sql_gen"


def _route_after_phase3(state: NLSQLState) -> str:
    """After phase3_assembler: if feedback_context is present, exit early to outer graph."""
    if state.get("feedback_context"):
        _fc = state.get("feedback_context", {})
        _log.info(
            "[supervisor] feedback_context present -> EXIT early to outer graph. "
            "original_query=%.80r original_sql_present=%s original_sql_len=%d feedback_id=%s",
            _fc.get("original_query", ""),
            bool(_fc.get("original_sql")),
            len(_fc.get("original_sql") or ""),
            _fc.get("feedback_id"),
        )
        return END
    return "phase4_context_validator"



def build_supervisor_graph():
    builder = StateGraph(NLSQLState)

    builder.add_node("feedback", feedback_node)
    builder.add_node("grounding", grounding_node)
    builder.add_node("feedback_table_match", feedback_table_match_node)
    builder.add_node("conflict_interrupt", conflict_interrupt_node)
    builder.add_node("stale_interrupt", stale_interrupt_node)
    builder.add_node("dual_interrupt", dual_interrupt_node)
    builder.add_node("group_hop_planner", group_hop_planner_node)
    builder.add_node("planner", planner_node)
    builder.add_node("phase3_assembler", phase3_assembler_node)
    builder.add_node("phase4_context_validator", phase4_context_validator_node)
    builder.add_node("phase5_sql_gen", phase5_sql_gen_node)

    # Conditional entry — feedback for new queries, phase5-only for retries (#11).
    builder.add_conditional_edges(
        START,
        _route_supervisor_entry,
        {
            "feedback":       "feedback",
            "phase5_sql_gen": "phase5_sql_gen",
        },
    )

    builder.add_conditional_edges(
        "feedback",
        _route_after_feedback,
        {
            "grounding":  "grounding",
            "validator":  END,           # early_sql set → outer graph routes to validator
        },
    )
    builder.add_conditional_edges(
        "grounding",
        _route_after_grounding,
        {
            "conflict_interrupt": "conflict_interrupt",
            "stale_interrupt":    "stale_interrupt",
            "dual_interrupt":     "dual_interrupt",
            "group_hop_planner":  "group_hop_planner",
            "planner":            "feedback_table_match",
            "end":                END,
        },
    )
    builder.add_conditional_edges(
        "conflict_interrupt",
        _route_after_conflict,
        {
            "grounding": "grounding",
            "end": END,
        },
    )
    builder.add_edge("stale_interrupt",    "grounding")
    builder.add_conditional_edges(
        "dual_interrupt",
        _route_after_dual,
        {
            "dual_interrupt": "dual_interrupt",
            "grounding":      "grounding",
            "end":            END,
        },
    )
    builder.add_edge("group_hop_planner", END)
    builder.add_edge("feedback_table_match", "planner")
    builder.add_conditional_edges(
        "planner",
        _route_after_planner,
        {
            "planner":          "planner",
            "grounding":        "grounding",
            "phase3_assembler": "phase3_assembler",
        },
    )
    builder.add_conditional_edges(
        "phase3_assembler",
        _route_after_phase3,
        {
            "phase4_context_validator": "phase4_context_validator",
            END: END,
        },
    )


    builder.add_conditional_edges(
        "phase4_context_validator",
        _route_after_phase4,
        {
            "planner":                  "planner",                  # replan_planner or replan
            "grounding":                "grounding",                # clarified metric/entities
            "phase5_sql_gen":           "phase5_sql_gen",           # proceed / proceed_forced
            "phase4_context_validator": "phase4_context_validator", # phase4_clarification_pending: interrupt pass
            END:                         END,
        },
    )

    builder.add_edge("phase5_sql_gen", END)

    return builder.compile()


_supervisor_graph = None


def get_supervisor_graph():
    global _supervisor_graph
    if _supervisor_graph is None:
        _supervisor_graph = build_supervisor_graph()
    return _supervisor_graph


def invalidate_supervisor_graph() -> None:
    global _supervisor_graph
    _supervisor_graph = None
