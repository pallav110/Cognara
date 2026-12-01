"""Wrap run_explorer() as an outer-graph node."""

from __future__ import annotations

import logging

from langchain_core.callbacks.manager import adispatch_custom_event
from langchain_core.runnables import RunnableConfig

from nlsql.fallback.state_handoff import resolve_explorer_tables
from simple_nlsql.catalog_resolve import resolve_pinned_catalog_for_explorer
from simple_nlsql.schema_explorer.contracts import ExplorerBudgets, ExplorerRequest, ExplorerResult
from simple_nlsql.schema_explorer.env_budgets import explorer_budgets_from_env
from simple_nlsql.schema_explorer.graph import run_explorer
from simple_nlsql.schema_explorer.reexplore import run_required_reads
from simple_nlsql.state import SimpleNLSQLState

logger = logging.getLogger(__name__)


def _explorer_question(state: SimpleNLSQLState) -> str:
    enriched = str(state.get("explorer_question") or "").strip()
    if enriched:
        return enriched
    return str(state.get("query") or "")


def _explorer_budgets(state: SimpleNLSQLState) -> ExplorerBudgets:
    if state.get("fallback_attempted"):
        return explorer_budgets_from_env()
    return ExplorerBudgets()


def _build_explorer_request(state: SimpleNLSQLState) -> ExplorerRequest:
    snapshot_id = str(state.get("snapshot_id") or "")
    if not snapshot_id:
        raise ValueError("explorer_node requires snapshot_id from snapshot_pin")

    effective_tables = resolve_explorer_tables(state)
    if not effective_tables:
        effective_tables = list(state.get("effective_tables") or [])
    connection_id_raw = state.get("connection_id") or "0"
    try:
        connection_id = int(connection_id_raw)
    except (TypeError, ValueError):
        connection_id = 0

    user_id_raw = state.get("user_id") or ""
    user_id = int(user_id_raw) if str(user_id_raw).isdigit() else None

    dialect = str(state.get("sql_dialect") or state.get("db_type") or "mysql")
    join_policy = state.get("join_execution_policy") or "notebook"
    required_reads = list(state.get("explorer_required_reads") or [])

    catalog_source = str(state.get("catalog_source") or "ddl")
    if catalog_source not in {"metakb", "live_fallback", "ddl", "unavailable"}:
        catalog_source = "ddl"

    return ExplorerRequest(
        question=_explorer_question(state),
        snapshot_id=snapshot_id,
        effective_tables=effective_tables,
        dialect=dialect,
        company_code=str(state.get("company_code") or ""),
        connection_id=connection_id,
        user_id=user_id,
        join_execution_policy=join_policy,
        budgets=_explorer_budgets(state),
        structured_intent=state.get("structured_intent"),
        required_reads=required_reads,
        catalog_source=catalog_source,
        metakb_catalog_id=state.get("metakb_catalog_id"),
        metakb_generation=state.get("metakb_generation"),
    )


async def explorer_node(state: SimpleNLSQLState, config: RunnableConfig | None = None) -> dict:
    request = _build_explorer_request(state)
    required_reads = list(state.get("explorer_required_reads") or [])
    configurable = (config or {}).get("configurable") or {}
    db = configurable.get("db")
    pinned_catalog = await resolve_pinned_catalog_for_explorer(request, config=config)

    if required_reads:
        existing = ExplorerResult.model_validate(state.get("schema_explorer_result") or {})
        logger.info(
            "[explorer] targeted re-read tables=%s snapshot_id=%s",
            required_reads,
            request.snapshot_id,
        )
        result = await run_required_reads(
            request,
            existing=existing,
            tables=required_reads,
            db=db,
            catalog=pinned_catalog,
        )
    else:
        logger.info(
            "[explorer] starting snapshot_id=%s catalog_source=%s tables=%d question=%r",
            request.snapshot_id,
            request.catalog_source,
            len(request.effective_tables),
            _explorer_question(state)[:80],
        )
        result = await run_explorer(request, db=db, catalog=pinned_catalog)

    stats = result.stats
    await adispatch_custom_event(
        "schema_search_progress",
        {
            "search_calls": stats.search_calls,
            "read_calls": stats.read_calls,
            "model_calls": stats.model_calls,
        },
    )
    await adispatch_custom_event(
        "schema_relationship_check",
        {
            "reads": len(result.observed_catalog),
            "relationships": len(result.relationships),
            "rejected_paths": len(result.rejected_paths),
        },
    )
    await adispatch_custom_event(
        "schema_explorer_completed",
        {
            "outcome": result.outcome,
            "duration_ms": stats.duration_ms,
            "stats": stats.model_dump(),
            "required_reads": required_reads or None,
        },
    )

    logger.info(
        "[explorer] completed outcome=%s tables=%d observed=%d relationships=%d duration_ms=%s",
        result.outcome,
        len(request.effective_tables),
        len(result.observed_catalog),
        len(result.relationships),
        stats.duration_ms,
    )

    updates: dict = {
        "schema_explorer_result": result.model_dump(),
        "explorer_outcome": result.outcome,
        "explorer_rerun": False,
        "explorer_required_reads": [],
    }
    if required_reads:
        updates["grain_reexplore"] = True
    return updates
