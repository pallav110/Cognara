"""Outer LangGraph for POST /simple-nl-sql/stream (Phase 4 glue)."""

from __future__ import annotations

import logging
import re

from langgraph.graph import END, START, StateGraph

from nlsql.checkpointer import get_checkpointer
from nlsql.nodes.meta_agent import meta_agent_node
from nlsql.nodes.mini_explainer import is_phase1_data_shape, is_social_reply, mini_explainer_node
from nlsql.post_graph.executer import executer_node
from nlsql.supervisor.phase1_breakdown import phase1_breakdown_node
from services.sql_guardrails import extract_join_paths_from_sql
from simple_nlsql.fallback_subgraph import get_fallback_subgraph
from simple_nlsql.nodes.explainer import explainer_node_wrapper
from simple_nlsql.nodes.validator import validator_node_wrapper
from simple_nlsql.state import SimpleNLSQLState

_log = logging.getLogger("simple_nlsql.graph")


async def run_node(state: SimpleNLSQLState) -> dict:
    """Run mode: inject user-supplied SQL and detect tables from it."""
    run_sql = (state.get("run_sql") or "").strip()
    tables = re.findall(r"(?:FROM|JOIN)\s+`?(\w+)`?", run_sql, re.IGNORECASE)
    dialect = str(state.get("sql_dialect") or state.get("db_type") or "mysql")
    join_paths = extract_join_paths_from_sql(run_sql, dialect=dialect)
    return {
        "generated_sql": run_sql,
        "grounded_tables": list(dict.fromkeys(tables)),
        "join_conditions": join_paths,
        "join_proofs": {"status": "success" if join_paths else "not_needed", "proofs": join_paths},
        "skip_join_guardrail": False,
    }


def _route_from_start(state: SimpleNLSQLState) -> str:
    if state.get("run_sql"):
        return "run_node"
    if is_social_reply(state.get("query") or ""):
        _log.info("[graph] social reply → mini_explainer")
        return "mini_explainer"
    return "phase1_breakdown"


def _route_after_phase1(state: SimpleNLSQLState) -> str:
    si = state.get("structured_intent") or {}
    shape = str(si.get("query_shape") or "").lower()
    if shape in {"greeting", "conversational"}:
        return "mini_explainer"
    if state.get("intent_refresh_complete"):
        return "explorer_pipeline"
    return "mini_explainer"


def _route_after_mini_explainer(state: SimpleNLSQLState) -> str:
    if state.get("mini_explainer_pending_clarification") or state.get(
        "mini_explainer_pending_intent_clarification"
    ):
        return "mini_explainer"

    if state.get("intent_needs_refresh"):
        return "phase1_breakdown"

    if state.get("final_response"):
        return "end"

    ic = state.get("intent_classification") or {}
    follow_up = state.get("follow_up_type", "new")
    is_data = ic.get("is_data_query", False)
    is_meta = ic.get("is_meta", False)
    is_company = ic.get("is_company_query", False)

    if is_meta or is_company:
        return "meta_agent"

    shape = str((state.get("structured_intent") or {}).get("query_shape") or "").lower()
    if shape in {"greeting", "conversational"}:
        return "end"

    if not is_phase1_data_shape(shape) and (
        ic.get("meta_route") in {"outofscope", "simple_greeting", "incontext"}
        or ic.get("intent") in {"time_date", "conversational"}
    ):
        return "end"

    if ic.get("is_conversational") and not is_data:
        return "end"

    if state.get("connection_error") and is_data:
        return "explainer"

    if is_data:
        # v1: follow-ups re-run the explorer; do not route to sql_modifier.
        _log.info("[graph] data query follow_up=%s → explorer_pipeline", follow_up)
        return "explorer_pipeline"

    return "end"


def _route_after_executer(state: SimpleNLSQLState) -> str:
    return "end"


def _route_after_validation_run(state: SimpleNLSQLState) -> str:
    """run_node path: injected SQL has no explorer evidence to retry from."""
    if not state.get("validation_passed", False):
        return "explainer"
    if state.get("sql_only"):
        return "end"
    return "executer"


def build_graph():
    explorer_pipeline = get_fallback_subgraph(state_schema=SimpleNLSQLState)

    builder = StateGraph(SimpleNLSQLState)

    builder.add_node("phase1_breakdown", phase1_breakdown_node)
    builder.add_node("mini_explainer", mini_explainer_node)
    builder.add_node("meta_agent", meta_agent_node)
    builder.add_node("explorer_pipeline", explorer_pipeline)
    builder.add_node("validator", validator_node_wrapper)
    builder.add_node("executer", executer_node)
    builder.add_node("explainer", explainer_node_wrapper)
    builder.add_node("run_node", run_node)

    builder.add_conditional_edges(
        START,
        _route_from_start,
        {
            "run_node": "run_node",
            "phase1_breakdown": "phase1_breakdown",
            "mini_explainer": "mini_explainer",
        },
    )
    builder.add_edge("run_node", "validator")

    builder.add_conditional_edges(
        "phase1_breakdown",
        _route_after_phase1,
        {
            "mini_explainer": "mini_explainer",
            "explorer_pipeline": "explorer_pipeline",
        },
    )

    builder.add_conditional_edges(
        "mini_explainer",
        _route_after_mini_explainer,
        {
            "phase1_breakdown": "phase1_breakdown",
            "mini_explainer": "mini_explainer",
            "end": END,
            "meta_agent": "meta_agent",
            "explorer_pipeline": "explorer_pipeline",
            "explainer": "explainer",
        },
    )

    builder.add_edge("explorer_pipeline", END)

    builder.add_conditional_edges(
        "validator",
        _route_after_validation_run,
        {
            "executer": "executer",
            "explainer": "explainer",
            "end": END,
        },
    )

    builder.add_conditional_edges(
        "executer",
        _route_after_executer,
        {
            "end": END,
        },
    )

    builder.add_edge("explainer", END)
    builder.add_edge("meta_agent", END)

    return builder.compile(checkpointer=get_checkpointer())


_graph = None


def get_graph():
    global _graph
    if _graph is None:
        _graph = build_graph()
    return _graph
