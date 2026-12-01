"""LangGraph fallback subgraph: Jev snapshot → four phases → guardrails → execute."""

from __future__ import annotations

import logging
from typing import Any

from langchain_core.callbacks.manager import adispatch_custom_event
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from jev_nlsql.catalog_context import build_column_context_from_catalog
from jev_nlsql.pipeline import (
    PipelineConfig,
    generate_sql_with_checker,
    phase1_expand_query,
    phase2_score_tables,
    phase3_score_joins,
)
from jev_nlsql.prompts import enrich_validation_feedback
from jev_nlsql.store import filter_for_effective_tables, load_ready_snapshot
from jev_nlsql.types import CatalogSnapshot, JoinEdge, JoinGraph
from nlsql.post_graph.executer import executer_node
from nlsql.post_graph.synthesiser import synthesiser_node
from nlsql.post_graph.validator import MAX_RETRIES, validator_node
from services.llm_provider import get_llm, get_llm_lite
from simple_nlsql.nodes.explainer import explainer_node_wrapper

_log = logging.getLogger("jev_nlsql.subgraph")

SNAPSHOT_NOT_READY_MESSAGE = (
    "The schema snapshot for this connection is not ready yet. "
    "Please try again after the connection metadata refresh completes."
)


async def _jev_service_blocked_updates(
    *,
    message: str,
    reason: str,
    config: RunnableConfig,
) -> dict[str, Any]:
    await adispatch_custom_event(
        "schema_explorer_blocked",
        {
            "outcome": "jev_service_unavailable",
            "reason": reason,
            "catalog_source": "jev_unavailable",
        },
        config=config,
    )
    _log.warning("[jev_subgraph] Jev service blocked (%s): %s", reason, message)
    return {
        "schema_explorer_blocked": True,
        "schema_explorer_blocked_message": message,
        "final_response": message,
        "catalog_source": "jev_unavailable",
        "explorer_outcome": "jev_service_unavailable",
    }


async def _handle_jev_scoring_error(
    exc: BaseException,
    *,
    phase: str,
    config: RunnableConfig,
) -> dict[str, Any] | None:
    from jev_nlsql.jev_client import is_jev_service_error, user_message_for_jev_error

    if not is_jev_service_error(exc):
        return None
    _log.warning("[jev_subgraph] %s Jev scoring failed: %s", phase, exc)
    return await _jev_service_blocked_updates(
        message=user_message_for_jev_error(exc),
        reason=f"{phase}_jev_service_error",
        config=config,
    )


def _ctx(state: dict[str, Any]) -> dict[str, Any]:
    return dict(state.get("jev_pipeline_ctx") or {})


def _edge_records(edges: list[JoinEdge]) -> tuple[list[dict[str, str]], dict[str, Any]]:
    join_conditions: list[dict[str, str]] = []
    proofs: list[dict[str, str]] = []
    for edge in edges:
        record = {
            "from_table": edge.left_table,
            "from_col": edge.left_columns[0],
            "to_table": edge.right_table,
            "to_col": edge.right_columns[0],
            "left_table": edge.left_table,
            "right_table": edge.right_table,
            "predicate": edge.predicate(),
            "authority": edge.evidence,
        }
        join_conditions.append(record)
        proofs.append(dict(record))
    return join_conditions, {"proofs": proofs}


async def _load_snapshot_from_db(
    config: RunnableConfig | None,
    *,
    company_code: str,
    connection_id: int,
):
    configurable = (config or {}).get("configurable") or {}
    db = configurable.get("db")
    if db is not None:
        return await load_ready_snapshot(
            db,
            company_code=company_code,
            connection_id=connection_id,
        )

    from config.database import db_manager

    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()
    async with db_manager.SessionLocal() as db_session:
        return await load_ready_snapshot(
            db_session,
            company_code=company_code,
            connection_id=connection_id,
        )


async def load_snapshot_node(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
    from nlsql.fallback.state_handoff import resolve_explorer_tables

    company_code = str(state.get("company_code") or "")
    connection_id = state.get("connection_id")
    effective_tables = resolve_explorer_tables(state) or list(state.get("effective_tables") or [])

    if not company_code or connection_id in (None, ""):
        raise ValueError("jev subgraph requires company_code and connection_id")
    if not effective_tables:
        raise ValueError("jev subgraph requires non-empty effective_tables (RBAC)")

    try:
        connection_id_int = int(connection_id)
    except (TypeError, ValueError):
        raise ValueError("jev subgraph requires numeric connection_id") from None

    loaded = await _load_snapshot_from_db(
        config,
        company_code=company_code,
        connection_id=connection_id_int,
    )

    if loaded is None:
        await adispatch_custom_event(
            "schema_explorer_blocked",
            {
                "outcome": "schema_unavailable",
                "reason": "jev_snapshot_not_ready",
                "catalog_source": "jev_unavailable",
            },
            config=config,
        )
        return {
            "schema_explorer_blocked": True,
            "schema_explorer_blocked_message": SNAPSHOT_NOT_READY_MESSAGE,
            "final_response": SNAPSHOT_NOT_READY_MESSAGE,
            "response_mode": "data",
            "catalog_source": "jev_unavailable",
            "fallback_source": "jev_nlsql",
        }

    catalog, graph = filter_for_effective_tables(
        loaded.catalog,
        loaded.graph.edges,
        effective_tables,
    )

    await adispatch_custom_event(
        "schema_snapshot_loading",
        {
            "snapshot_id": loaded.catalog_fingerprint,
            "table_count": len(catalog.tables),
            "cache": "hit",
            "catalog_source": "jev_snapshot",
            "edge_count": len(graph.edges),
        },
        config=config,
    )

    _log.info(
        "[jev_subgraph] loaded snapshot connection_id=%s tables=%d edges=%d",
        connection_id_int,
        len(catalog.tables),
        len(graph.edges),
    )

    return {
        "jev_pipeline_ctx": {
            "catalog": catalog,
            "graph": graph,
            "compiler_version": loaded.compiler_version,
            "catalog_fingerprint": loaded.catalog_fingerprint,
        },
        "catalog_source": "jev_snapshot",
        "snapshot_id": loaded.catalog_fingerprint,
        "db_type": catalog.dialect,
        "sql_dialect": catalog.dialect,
        "join_execution_policy": "notebook",
        "skip_join_guardrail": False,
        "fallback_source": "jev_nlsql",
        "available_tables": list(catalog.tables),
        "column_context": build_column_context_from_catalog(catalog),
    }


async def phase1_expand_node(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
    query = str(state.get("explorer_question") or state.get("query") or "").strip()
    await adispatch_custom_event("phase1_start", {"message": "Expanding the question..."}, config=config)

    expanded = phase1_expand_query(query, get_llm_lite())
    ctx = _ctx(state)
    ctx["expanded_sentence"] = expanded

    await adispatch_custom_event(
        "phase1_complete",
        {"summary": "Expanded the question", "expanded_sentence": expanded},
        config=config,
    )
    return {"jev_pipeline_ctx": ctx, "jev_expanded_sentence": expanded}


async def phase2_tables_node(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
    from jev_nlsql.jev_client import get_jev_classifier

    ctx = _ctx(state)
    catalog: CatalogSnapshot = ctx["catalog"]
    graph: JoinGraph = ctx["graph"]
    expanded = str(ctx.get("expanded_sentence") or state.get("jev_expanded_sentence") or "")

    await adispatch_custom_event("phase2_start", {"message": "Scoring relevant tables..."}, config=config)
    try:
        grounded = phase2_score_tables(
            get_jev_classifier(),
            expanded,
            catalog,
            graph,
            config=PipelineConfig(),
        )
    except Exception as exc:
        blocked = await _handle_jev_scoring_error(exc, phase="phase2_tables", config=config)
        if blocked is not None:
            return blocked
        raise
    grounded_tables = [name for name, _score in grounded]
    ctx["grounded_tables"] = grounded_tables

    await adispatch_custom_event(
        "phase2_complete",
        {"summary": f"Grounded {len(grounded_tables)} tables", "tables": grounded_tables},
        config=config,
    )
    return {"jev_pipeline_ctx": ctx, "grounded_tables": grounded_tables}


async def phase3_joins_node(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
    from jev_nlsql.jev_client import get_jev_classifier

    ctx = _ctx(state)
    catalog: CatalogSnapshot = ctx["catalog"]
    graph: JoinGraph = ctx["graph"]
    expanded = str(ctx.get("expanded_sentence") or state.get("jev_expanded_sentence") or "")
    grounded_tables = list(ctx.get("grounded_tables") or state.get("grounded_tables") or [])

    await adispatch_custom_event("phase3_start", {"message": "Selecting join relationships..."}, config=config)
    try:
        selected_edges, bridge_tables, low_confidence = phase3_score_joins(
            get_jev_classifier(),
            expanded,
            grounded_tables,
            catalog,
            graph,
            config=PipelineConfig(),
        )
    except Exception as exc:
        blocked = await _handle_jev_scoring_error(exc, phase="phase3_joins", config=config)
        if blocked is not None:
            return blocked
        raise
    ctx["selected_edges"] = selected_edges
    ctx["bridge_tables"] = bridge_tables
    ctx["low_confidence_joins"] = low_confidence

    join_conditions, join_proofs = _edge_records(selected_edges)
    active_tables = list(
        dict.fromkeys(grounded_tables + [name for name in bridge_tables if name in catalog.tables])
    )

    await adispatch_custom_event(
        "phase3_complete",
        {
            "summary": f"Selected {len(selected_edges)} joins",
            "join_count": len(selected_edges),
            "bridge_tables": bridge_tables,
            "low_confidence_joins": low_confidence,
        },
        config=config,
    )
    return {
        "jev_pipeline_ctx": ctx,
        "grounded_tables": active_tables,
        "join_conditions": join_conditions,
        "join_proofs": join_proofs,
        "jev_low_confidence_joins": low_confidence,
    }


async def phase4_sql_node(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
    ctx = _ctx(state)
    catalog: CatalogSnapshot = ctx["catalog"]
    expanded = str(ctx.get("expanded_sentence") or state.get("jev_expanded_sentence") or "")
    query = str(state.get("query") or state.get("explorer_question") or "").strip()
    structured_intent = state.get("structured_intent") or {}
    validation_errors = [
        str(error).strip()
        for error in (state.get("validation_errors") or [])
        if str(error).strip()
    ]
    validation_feedback = (
        enrich_validation_feedback(
            validation_errors,
            structured_intent=structured_intent,
            query=query,
        )
        if validation_errors
        else None
    )
    grounded_tables = list(ctx.get("grounded_tables") or state.get("grounded_tables") or [])
    bridge_tables = list(ctx.get("bridge_tables") or [])
    selected_edges = list(ctx.get("selected_edges") or [])
    active_tables = list(
        dict.fromkeys(grounded_tables + [name for name in bridge_tables if name in catalog.tables])
    )
    retry = state.get("sql_retry_count") or 0

    await adispatch_custom_event(
        "phase4_start",
        {"message": "Generating SQL...", "retry": retry},
        config=config,
    )
    sql, checker_errors = generate_sql_with_checker(
        query,
        expanded,
        active_tables,
        selected_edges,
        catalog,
        get_llm(),  # Phase 4 SQL generation: gpt-5.6-terra (Phase 1 stays on Luna)
        structured_intent=structured_intent,
        validation_feedback=validation_feedback,
    )

    await adispatch_custom_event(
        "phase4_complete",
        {
            "summary": "Generated SQL" if not checker_errors else "SQL needs review",
            "validation_passed": not checker_errors,
            "retry": retry,
        },
        config=config,
    )

    return {
        "generated_sql": sql,
        "column_context": build_column_context_from_catalog(catalog),
        "jev_pipeline_summary": {
            "expanded_sentence": expanded,
            "grounded_tables": active_tables,
            "join_conditions": [edge.predicate() for edge in selected_edges],
            "low_confidence_joins": bool(ctx.get("low_confidence_joins")),
            "tables_used": active_tables,
            "syntax_valid": not checker_errors,
        },
    }


def _route_after_load(state: dict[str, Any]) -> str:
    if state.get("schema_explorer_blocked"):
        return "explainer"
    return "phase1_expand"


def _route_after_phase2(state: dict[str, Any]) -> str:
    if state.get("schema_explorer_blocked"):
        return "explainer"
    return "phase3_joins"


def _route_after_phase3(state: dict[str, Any]) -> str:
    if state.get("schema_explorer_blocked"):
        return "explainer"
    return "phase4_sql"


def _route_after_validator(state: dict[str, Any]) -> str:
    if state.get("sql_only"):
        return "end"
    if not state.get("validation_passed", False):
        if state.get("early_sql"):
            return "explainer"
        if state.get("join_guardrail_blocked"):
            return "explainer"
        retry = state.get("sql_retry_count") or 0
        if retry < MAX_RETRIES:
            return "phase4_sql"
        return "explainer"
    return "executer"


def build_fallback_subgraph(*, state_schema: type):
    """Jev snapshot → four phases → guardrails → execute → synthesise → explain."""
    builder = StateGraph(state_schema)

    builder.add_node("load_snapshot", load_snapshot_node)
    builder.add_node("phase1_expand", phase1_expand_node)
    builder.add_node("phase2_tables", phase2_tables_node)
    builder.add_node("phase3_joins", phase3_joins_node)
    builder.add_node("phase4_sql", phase4_sql_node)
    builder.add_node("validator", validator_node)
    builder.add_node("executer", executer_node)
    builder.add_node("synthesiser", synthesiser_node)
    builder.add_node("explainer", explainer_node_wrapper)

    builder.add_edge(START, "load_snapshot")
    builder.add_conditional_edges(
        "load_snapshot",
        _route_after_load,
        {
            "phase1_expand": "phase1_expand",
            "explainer": "explainer",
        },
    )
    builder.add_edge("phase1_expand", "phase2_tables")
    builder.add_conditional_edges(
        "phase2_tables",
        _route_after_phase2,
        {
            "phase3_joins": "phase3_joins",
            "explainer": "explainer",
        },
    )
    builder.add_conditional_edges(
        "phase3_joins",
        _route_after_phase3,
        {
            "phase4_sql": "phase4_sql",
            "explainer": "explainer",
        },
    )
    builder.add_edge("phase4_sql", "validator")
    builder.add_conditional_edges(
        "validator",
        _route_after_validator,
        {
            "phase4_sql": "phase4_sql",
            "executer": "executer",
            "explainer": "explainer",
            "end": END,
        },
    )
    builder.add_edge("executer", "synthesiser")
    builder.add_edge("synthesiser", "explainer")
    builder.add_edge("explainer", END)

    return builder.compile()


_fallback_subgraphs: dict[type, Any] = {}


def get_fallback_subgraph(*, state_schema: type):
    compiled = _fallback_subgraphs.get(state_schema)
    if compiled is None:
        compiled = build_fallback_subgraph(state_schema=state_schema)
        _fallback_subgraphs[state_schema] = compiled
    return compiled
