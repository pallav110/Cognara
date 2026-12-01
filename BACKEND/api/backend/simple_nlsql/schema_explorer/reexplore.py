"""Targeted re-read of unread tables and merge into existing explorer evidence."""

from __future__ import annotations

import time

from simple_nlsql.schema_explorer.contracts import (
    ExplorerRequest,
    ExplorerResult,
    ExplorerStats,
)
from metakb.query.types import PublishedCatalogSnapshot
from simple_nlsql.schema_explorer.graph import _resolve_catalog, _resolve_snapshot
from simple_nlsql.schema_explorer.merge import MergeState, new_merge_state
from simple_nlsql.schema_explorer.middleware.merge import apply_merge_after_tool
from simple_nlsql.schema_explorer.outcome import build_explorer_result
from simple_nlsql.schema_explorer.relationships import apply_validation_to_state
from simple_nlsql.schema_explorer.state import ExplorerState
from simple_nlsql.schema_explorer.tools import build_tool_context, read_schema


def merge_state_from_result(existing: ExplorerResult) -> MergeState:
    """Rehydrate merge state from a prior ExplorerResult."""
    state = new_merge_state(existing.snapshot_id)
    state.observed_catalog = dict(existing.observed_catalog)
    state.relationships = {edge.edge_key: edge for edge in existing.relationships}
    state.rejected_paths = list(existing.rejected_paths)
    state.seen_tables = set(existing.observed_catalog.keys())
    for table in existing.observed_catalog.values():
        for col in table.columns:
            state.seen_columns.add(f"{table.table}.{col.name}")
    state.canonical_path = list(existing.canonical_path)
    state.decision_summaries = list(existing.decision_summaries)
    if existing.grounded_evidence is not None:
        state.grounded_evidence = existing.grounded_evidence
    return state


def _explorer_state_from_result(existing: ExplorerResult) -> ExplorerState:
    return ExplorerState(
        messages=[],
        question="",
        phase="TRACE",
        search_terms=list(existing.search_terms),
        action_fingerprints=list(existing.fingerprints),
        decision_summaries=list(existing.decision_summaries),
    )


async def _tool_context_for_request(
    request: ExplorerRequest,
    *,
    db=None,
    catalog: PublishedCatalogSnapshot | None = None,
):
    effective = sorted({t.strip() for t in request.effective_tables if t.strip()})
    if request.catalog_source == "metakb":
        resolved_catalog = await _resolve_catalog(
            request,
            db,
            pinned_catalog=catalog,
        )
        if resolved_catalog is None:
            raise ValueError("MetaKB catalog is not ready for this connection")
        return build_tool_context(effective_tables=effective, catalog=resolved_catalog)
    snapshot = _resolve_snapshot(request)
    return build_tool_context(effective_tables=effective, snapshot=snapshot)


async def run_required_reads(
    request: ExplorerRequest,
    *,
    existing: ExplorerResult,
    tables: list[str],
    db=None,
    catalog: PublishedCatalogSnapshot | None = None,
) -> ExplorerResult:
    """Read one or more required tables and merge into existing explorer evidence."""
    started = time.monotonic()
    tool_context = await _tool_context_for_request(request, db=db, catalog=catalog)
    merge_state = merge_state_from_result(existing)

    read_count = 0
    for table_name in tables:
        name = str(table_name).strip()
        if not name or name in merge_state.observed_catalog:
            continue
        response = read_schema(name, tool_context)
        if not response.ok:
            continue
        apply_merge_after_tool(
            merge_state,
            "read_schema",
            response,
            table_index=tool_context.table_index,
            effective_tables=tool_context.effective_tables,
            structured_intent=request.structured_intent,
        )
        read_count += 1

    apply_validation_to_state(
        merge_state,
        effective_tables=tool_context.effective_tables,
        table_index=tool_context.table_index,
    )

    prior_stats = existing.stats
    stats = ExplorerStats(
        model_calls=prior_stats.model_calls,
        search_calls=prior_stats.search_calls,
        read_calls=prior_stats.read_calls + read_count,
        gain_events=prior_stats.gain_events,
        zero_gain_streak_max=prior_stats.zero_gain_streak_max,
        duration_ms=prior_stats.duration_ms + int((time.monotonic() - started) * 1000),
        phase_switches=prior_stats.phase_switches,
        trace_model_calls=prior_stats.trace_model_calls,
        bootstrap_search_count=prior_stats.bootstrap_search_count,
    )

    agent_state = _explorer_state_from_result(existing)
    return build_explorer_result(
        state=agent_state,
        merge_state=merge_state,
        request=request,
        stats=stats,
        search_terms=list(existing.search_terms) or list(request.search_terms),
    )
