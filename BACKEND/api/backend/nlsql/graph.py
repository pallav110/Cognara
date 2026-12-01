import logging
import re
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.graph import StateGraph, START, END
from nlsql.state import NLSQLState
from nlsql.supervisor.phase1_breakdown import phase1_breakdown_node
from nlsql.follow_ups import recovery_node, should_recover
from nlsql.nodes.mini_explainer import is_phase1_data_shape, is_social_reply, mini_explainer_node
from nlsql.nodes.meta_agent import meta_agent_node
from nlsql.nodes.sql_modifier import sql_modifier_node
from nlsql.supervisor.graph import get_supervisor_graph
from nlsql.post_graph.validator import validator_node
from nlsql.post_graph.executer import executer_node
from nlsql.post_graph.group_hop_executer import group_hop_executer_node
from nlsql.post_graph.reflector import reflector_node
from nlsql.post_graph.synthesiser import synthesiser_node
from nlsql.post_graph.explainer import explainer_node
from nlsql.checkpointer import get_checkpointer
from nlsql.feedback_sql.sql_n_best_generator import sql_n_best_generator_node
from services.sql_guardrails import extract_join_paths_from_sql
from nlsql.feedback_sql.batch_executor import batch_executor_node
from nlsql.feedback_sql.batch_reflector import batch_reflector_node
from nlsql.feedback_sql.batch_validator import batch_validator_node
from nlsql.feedback_sql.sql_ranker import sql_ranker_node
from nlsql.fallback.prepare import fallback_prepare_node
from nlsql.fallback.trigger import should_trigger_simple_nlsql_fallback
from nlsql.group_grounding import route_outer_after_supervisor_group
from simple_nlsql.fallback_subgraph import get_fallback_subgraph


_log = logging.getLogger("nlsql.graph")

MAX_SQL_RETRIES = 3
NLSQL_GRAPH_RECURSION_LIMIT = 25


async def run_node(state: NLSQLState) -> dict:
    """Run mode: inject user-supplied SQL and detect tables from it."""
    run_sql = (state.get("run_sql") or "").strip()
    # Capture schema-qualified table names (backtick-quoted or bare). An
    # unqualified ``(\w+)`` pattern stops at the dot, so ``FROM olist_test.order_items``
    # yielded just ``olist_test`` — the schema, not the table. grounded_tables then
    # disagreed with the SQL and the validator blocked the turn.
    tables = re.findall(r'(?:FROM|JOIN)\s+`?(\w+(?:\.\w+)?)`?', run_sql, re.IGNORECASE)
    dialect = str(state.get("sql_dialect") or state.get("db_type") or "mysql")
    join_paths = extract_join_paths_from_sql(run_sql, dialect=dialect)
    return {
        "generated_sql": run_sql,
        "grounded_tables": list(dict.fromkeys(tables)),
        "join_conditions": join_paths,
        "join_proofs": {"status": "success" if join_paths else "not_needed", "proofs": join_paths},
        "skip_join_guardrail": False,
    }


def _route_from_start(state: NLSQLState) -> str:
    """Route based on mode: run, preview (sql_only), or normal query."""
    if state.get("run_sql"):
        return "run_node"
    if state.get("is_dashboard_modification") or state.get("is_report_modification"):
        return "sql_modifier"
    if state.get("is_dashboard_assist"):
        return "phase1_breakdown"
    if state.get("sql_only"):
        return "supervisor"
    if is_social_reply(state.get("query") or ""):
        _log.info("[graph] social reply → mini_explainer (skip phase1)")
        return "mini_explainer"
    return "phase1_breakdown"


def _route_after_phase1(state: NLSQLState) -> str:
    """After phase1: re-run path (post-clarification) goes to supervisor; else mini_explainer."""
    si = state.get("structured_intent") or {}
    shape = str(si.get("query_shape") or "").lower()
    if shape in {"greeting", "conversational"}:
        _log.info("[graph] phase1 query_shape=%s → mini_explainer", shape)
        return "mini_explainer"
    if state.get("intent_refresh_complete"):
        if state.get("direct_simple_nlsql_fallback") and not state.get("final_response"):
            reason = str(state.get("direct_fallback_reason") or "kb_unpublished")
            _log.info(
                "[graph] phase1 refresh complete + direct simple-nlsql (%s) → fallback_prepare",
                reason,
            )
            return "fallback_prepare"
        _log.info("[graph] phase1 refresh complete → supervisor")
        return "supervisor"
    return "mini_explainer"


def _route_after_mini_explainer(state: NLSQLState) -> str:
    """Route after mini_explainer.

    mini_explainer has already:
      - handled non-data queries inline (final_response set)
      - handled clarification via interrupt
      - set intent_classification + follow_up_type

    Routing:
      - intent_needs_refresh      → phase1_breakdown (re-run with clarification answer)
      - final_response set        → END  (non-data handled inline)
      - meta routes / company     → meta_agent
      - is_data + follow-up       → sql_modifier
      - is_data + new             → supervisor
    """
    if state.get("mini_explainer_pending_clarification") or state.get("mini_explainer_pending_intent_clarification"):
        _log.info("[graph] mini_explainer clarification pending → mini_explainer (second-pass interrupt)")
        return "mini_explainer"

    if state.get("intent_needs_refresh"):
        _log.info("[graph] mini_explainer clarified → phase1_breakdown (intent refresh)")
        return "phase1_breakdown"

    if state.get("direct_simple_nlsql_fallback"):
        if state.get("final_response"):
            _log.info("[graph] direct simple-nlsql non-data response → END")
            return "end"
        reason = str(state.get("direct_fallback_reason") or "kb_unpublished")
        _log.info(
            "[graph] direct simple-nlsql (%s) → fallback_prepare",
            reason,
        )
        return "fallback_prepare"

    # Non-data handled inline — final_response already set
    if state.get("final_response"):
        _log.info("[graph] mini_explainer handled inline → END")
        return "end"

    ic        = state.get("intent_classification") or {}
    follow_up = state.get("follow_up_type", "new")
    is_data   = ic.get("is_data_query", False)
    is_meta   = ic.get("is_meta", False)
    is_company = ic.get("is_company_query", False)

    if is_meta or is_company:
        _log.info("[graph] mini_explainer → meta_agent (is_meta=%s is_company=%s)", is_meta, is_company)
        return "meta_agent"

    # Honor phase1 non-data shapes and classifier signals unless phase1 already
    # committed to a data query (new_data / follow_up).
    shape = str((state.get("structured_intent") or {}).get("query_shape") or "").lower()
    if shape in {"greeting", "conversational"}:
        _log.info(
            "[graph] mini_explainer non-data phase1 shape=%s → END",
            shape,
        )
        return "end"

    if not is_phase1_data_shape(shape) and (
        ic.get("meta_route") in {"outofscope", "simple_greeting", "incontext"}
        or ic.get("intent") in {"time_date", "conversational"}
    ):
        _log.info(
            "[graph] mini_explainer non-data LLM signal shape=%s intent=%s meta_route=%s → END",
            shape, ic.get("intent"), ic.get("meta_route"),
        )
        return "end"

    if ic.get("is_conversational") and not is_data:
        _log.info("[graph] mini_explainer conversational → END")
        return "end"

    if is_data and follow_up in ("refine", "extend", "repeat"):
        _log.info("[graph] mini_explainer → sql_modifier (follow_up=%s)", follow_up)
        return "sql_modifier"

    _log.info("[graph] mini_explainer → supervisor (is_data=%s follow_up=%s)", is_data, follow_up)
    return "supervisor"


def _route_after_modifier(state: NLSQLState) -> str:
    if state.get("is_dashboard_modification") or state.get("is_report_modification"):
        sql = (state.get("generated_sql") or "").strip()
        if sql.upper().startswith(("SELECT", "WITH")):
            _log.info("[graph] dashboard/report modification → validator (skip supervisor)")
            return "validator"
        prior = (state.get("prior_sql") or "").strip()
        if prior.upper().startswith(("SELECT", "WITH")):
            _log.warning(
                "[graph] dashboard/report modification without generated_sql; "
                "using prior_sql for validator"
            )
            return "validator"
    mod_type = state.get("modification_type", "cosmetic")
    follow_up = state.get("follow_up_type", "new")
    if mod_type == "structural" or follow_up == "new":
        return "supervisor"
    return "validator"


def _route_after_supervisor(state: NLSQLState) -> str:
    """After supervisor: fallback handoff, terminal interrupt, terminal miss, feedback, else validator."""
    if should_trigger_simple_nlsql_fallback(state):
        _log.info("[graph] supervisor failure eligible for simple-nlsql fallback → fallback_prepare")
        return "fallback_prepare"

    from nlsql.supervisor.conflict_interrupt import TERMINAL_INTERRUPT_CODES

    failure = state.get("grounding_failure") or {}
    if (
        str(failure.get("code") or "") in TERMINAL_INTERRUPT_CODES
        and not state.get("generated_sql")
    ):
        _log.info(
            "[graph] terminal grounding failure=%s → explainer",
            failure.get("code"),
        )
        return "explainer"

    # Group multi-hop: skip SQL validator; execute hops then synthesize.
    group_route = route_outer_after_supervisor_group(state)
    if group_route is not None:
        _log.info(
            "[graph] multi_hop plan ready hops=%d → %s",
            len(state.get("hop_plan") or []),
            group_route,
        )
        return group_route

    if (state.get("final_response") or "").strip() and not (state.get("generated_sql") or "").strip():
        _log.info("[graph] supervisor terminal miss → END")
        return "end"
    if state.get("dual_path_resolved") and state.get("generated_sql"):
        _log.info("[graph] dual_path_resolved → reflector (skip re-validate/re-exec)")
        return "reflector"
    if state.get("feedback_context"):
        _log.info("[graph] feedback_context present -> routing to sql_n_best_generator")
        return "sql_n_best_generator"
    return "validator"


def _route_after_fallback_prepare(state: NLSQLState) -> str:
    if (state.get("fallback_trace") or {}).get("aborted"):
        _log.info(
            "[graph] fallback_prepare aborted reason=%s → END",
            (state.get("fallback_trace") or {}).get("reason"),
        )
        return "end"
    return "simple_nlsql_fallback"


def _route_after_validation(state: NLSQLState) -> str:
    passed = state.get("validation_passed", False)
    retry  = state.get("sql_retry_count") or 0
    sql_only = state.get("sql_only", False)

    if not passed:
        if state.get("early_sql"):
            return "explainer"
        if state.get("join_guardrail_blocked"):
            return "explainer"
        if retry < MAX_SQL_RETRIES:
            return "supervisor"
        if should_trigger_simple_nlsql_fallback(state, after_validation=True):
            _log.info(
                "[graph] validation exhausted (retry=%d) → fallback_prepare",
                retry,
            )
            return "fallback_prepare"
        return "explainer"

    if sql_only:
        return "end"    # preview: skip executer→reflector→synthesiser→explainer

    return "executer"


def _route_after_executer(state: NLSQLState) -> str:
    """Skip reflector→synthesiser→explainer for run mode."""
    if state.get("run_sql"):
        return "end"
    if should_recover(state):
        _log.info("[graph] empty result + force_answer → recovery (attempt %s)", state.get("recovery_attempt") or 0)
        return "recovery"
    return "reflector"


def _route_after_reflector(state: NLSQLState) -> str:
    """Result reflection (arch fix #4): retry SQL or proceed to synthesis.

    Bounded by reflection_count (the reflector increments it and self-stops at
    MAX_REFLECTIONS) — the reflector path does not bump sql_retry_count, so we
    must gate on the reflection budget here to keep the loop finite.
    """
    decision = state.get("reflection_decision", "proceed")
    if decision == "retry":
        return "supervisor"
    return "synthesiser"


async def _simple_nlsql_fallback_node(
    state: NLSQLState,
    config: RunnableConfig,
) -> dict[str, Any]:
    """Invoke Jev-Luna fallback subgraph (schema from jev_schema_snapshot)."""
    subgraph = get_fallback_subgraph(state_schema=NLSQLState)
    return await subgraph.ainvoke(state, config=config)


def build_graph():
    supervisor = get_supervisor_graph()

    builder = StateGraph(NLSQLState)

    # phase1 runs first for every query — captures intent before routing
    builder.add_node("phase1_breakdown", phase1_breakdown_node)
    builder.add_node("mini_explainer", mini_explainer_node)
    builder.add_node("meta_agent", meta_agent_node)
    builder.add_node("sql_modifier", sql_modifier_node)
    builder.add_node("supervisor", supervisor)
    builder.add_node("fallback_prepare", fallback_prepare_node)
    builder.add_node("simple_nlsql_fallback", _simple_nlsql_fallback_node)
    builder.add_node("validator", validator_node)
    builder.add_node("executer", executer_node)
    builder.add_node("group_hop_executer", group_hop_executer_node)
    builder.add_node("reflector", reflector_node)
    builder.add_node("synthesiser", synthesiser_node)
    builder.add_node("explainer", explainer_node)
    builder.add_node("recovery", recovery_node)
    
    # Add feedback regeneration nodes
    builder.add_node("sql_n_best_generator", sql_n_best_generator_node)
    builder.add_node("batch_executor", batch_executor_node)
    builder.add_node("batch_reflector", batch_reflector_node)
    builder.add_node("batch_validator", batch_validator_node)
    builder.add_node("sql_ranker", sql_ranker_node)


    # START route: run mode skips phase1/mini_explainer
    builder.add_node("run_node", run_node)
    builder.add_conditional_edges(
        START,
        _route_from_start,
        {
            "run_node": "run_node",
            "supervisor": "supervisor",
            "phase1_breakdown": "phase1_breakdown",
            "sql_modifier": "sql_modifier",
            "mini_explainer": "mini_explainer",
            "fallback_prepare": "fallback_prepare",
        },
    )
    builder.add_edge("run_node", "validator")

    # phase1_breakdown → mini_explainer (or supervisor after clarification refresh)
    builder.add_conditional_edges(
        "phase1_breakdown",
        _route_after_phase1,
        {
            "mini_explainer": "mini_explainer",
            "supervisor":     "supervisor",
            "fallback_prepare": "fallback_prepare",
        },
    )

    builder.add_conditional_edges(
        "mini_explainer",
        _route_after_mini_explainer,
        {
            "phase1_breakdown": "phase1_breakdown",
            "mini_explainer":   "mini_explainer",
            "end":              END,
            "meta_agent":       "meta_agent",
            "sql_modifier":     "sql_modifier",
            "supervisor":       "supervisor",
            "fallback_prepare": "fallback_prepare",
        },
    )

    builder.add_conditional_edges(
        "sql_modifier",
        _route_after_modifier,
        {
            "supervisor": "supervisor",
            "validator": "validator",
        },
    )

    # supervisor → validator always.
    # early_sql path: feedback_node already wrote generated_sql, validator runs normally.
    # normal path:    phase5_sql_gen wrote generated_sql, validator runs normally.
    # supervisor conditional routing
    builder.add_conditional_edges(
        "supervisor",
        _route_after_supervisor,
        {
            "fallback_prepare": "fallback_prepare",
            "sql_n_best_generator": "sql_n_best_generator",
            "validator": "validator",
            "group_hop_executer": "group_hop_executer",
            "reflector": "reflector",
            "end": END,
            "explainer": "explainer",
        },
    )

    builder.add_conditional_edges(
        "fallback_prepare",
        _route_after_fallback_prepare,
        {
            "simple_nlsql_fallback": "simple_nlsql_fallback",
            "end": END,
        },
    )
    builder.add_edge("simple_nlsql_fallback", END)

    # Wire feedback regeneration nodes
    builder.add_edge("sql_n_best_generator", "batch_executor")
    builder.add_edge("batch_executor", "batch_reflector")
    builder.add_edge("batch_reflector", "batch_validator")
    builder.add_edge("batch_validator", "sql_ranker")
    builder.add_edge("sql_ranker", END)


    builder.add_conditional_edges(
        "validator",
        _route_after_validation,
        {
            "supervisor": "supervisor",
            "executer": "executer",
            "explainer": "explainer",
            "fallback_prepare": "fallback_prepare",
            "end": END,
        },
    )

    # executer → reflector (normal) or END (run mode)
    builder.add_conditional_edges(
        "executer",
        _route_after_executer,
        {
            "reflector": "reflector",
            "recovery": "recovery",
            "end": END,
        },
    )
    # group multi-hop → synthesis (skip single-SQL reflector retries)
    builder.add_edge("group_hop_executer", "synthesiser")
    builder.add_edge("recovery", "sql_modifier")
    builder.add_conditional_edges(
        "reflector",
        _route_after_reflector,
        {
            "supervisor": "supervisor",
            "synthesiser": "synthesiser",
        },
    )

    builder.add_edge("synthesiser", "explainer")
    builder.add_edge("explainer", END)
    builder.add_edge("meta_agent", END)

    # #2: durable checkpointer (Postgres in prod, MemorySaver fallback in dev)
    return builder.compile(checkpointer=get_checkpointer())


_graph = None


def invalidate_graph() -> None:
    """Drop cached compiled graph (e.g. after checkpointer fallback)."""
    global _graph
    _graph = None
    try:
        from nlsql.supervisor.graph import invalidate_supervisor_graph
        invalidate_supervisor_graph()
    except Exception:
        pass


def get_graph():
    global _graph
    if _graph is None:
        _graph = build_graph()
    return _graph
