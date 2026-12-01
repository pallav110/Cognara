"""Parent explorer graph: term_expand → index → agent → outcome (Phase 3)."""

from __future__ import annotations

import logging
import time
from pathlib import Path

from langchain_core.messages import HumanMessage

from nlsql.agent_core.reasoning import (
    close_reasoning_stream,
    emit_reasoning_from_chunk,
)
from simple_nlsql.schema_explorer.contracts import ExplorerRequest, ExplorerResult, ExplorerStats
from simple_nlsql.schema_explorer.explorer import build_explorer_agent
from simple_nlsql.schema_explorer.index_message import format_table_index_message
from simple_nlsql.schema_explorer.merge import inject_table_index, new_merge_state
from simple_nlsql.schema_explorer.middleware.merge import apply_merge_after_tool
from simple_nlsql.schema_explorer.outcome import build_explorer_result, result_from_explorer_failure
from simple_nlsql.schema_explorer.snapshot.store import SchemaSnapshot, load_snapshot, snapshot_dir_for
from simple_nlsql.schema_explorer.state import ExplorerContext, ExplorerState
from simple_nlsql.schema_explorer.term_expand import expand_search_terms
from metakb.query import resolve_snapshot
from metakb.query.types import PublishedCatalogSnapshot
from simple_nlsql.catalog_resolve import validate_pinned_catalog
from simple_nlsql.schema_explorer.tools import build_tool_context, read_schema, search_schema
from simple_nlsql.schema_explorer.unread_candidates import list_unread_candidates
from simple_nlsql import settings as simple_nlsql_settings

logger = logging.getLogger(__name__)


def _explorer_reasoning_step(context: ExplorerContext, state: ExplorerState) -> str:
    return "trace"


async def _invoke_explorer_agent(
    agent,
    initial_state: ExplorerState,
    context: ExplorerContext,
    *,
    recursion_limit: int,
) -> ExplorerState:
    """Run the inner explorer agent, streaming TRACE reasoning to custom events."""
    config = {"recursion_limit": recursion_limit}
    if not simple_nlsql_settings.SIMPLE_NLSQL_STREAM_REASONING:
        return await agent.ainvoke(initial_state, context=context, config=config)

    final_state: ExplorerState = dict(initial_state)
    last_step = _explorer_reasoning_step(context, final_state)
    last_model_run: str | None = None

    async for mode, payload in agent.astream(
        initial_state,
        context=context,
        config=config,
        stream_mode=["values", "messages"],
    ):
        if mode == "values" and isinstance(payload, dict):
            final_state = payload
            continue

        if mode != "messages":
            continue

        msg_chunk, metadata = payload
        step = _explorer_reasoning_step(context, final_state)
        run_id = str(
            (metadata or {}).get("run_id")
            or (metadata or {}).get("langgraph_run_id")
            or ""
        )
        if run_id and last_model_run and run_id != last_model_run:
            await close_reasoning_stream(node="explorer", step=last_step)
        if run_id:
            last_model_run = run_id
        last_step = step
        await emit_reasoning_from_chunk(
            msg_chunk,
            node="explorer",
            step=step,
        )

    await close_reasoning_stream(node="explorer", step=last_step)
    return final_state


def _resolve_snapshot(request: ExplorerRequest, snapshot_dir: Path | None = None) -> SchemaSnapshot:
    directory = snapshot_dir or snapshot_dir_for(request.company_code, request.connection_id)
    snapshot = load_snapshot(directory)
    if snapshot.meta.snapshot_id != request.snapshot_id:
        raise ValueError(
            f"Snapshot id mismatch: request={request.snapshot_id!r} "
            f"on-disk={snapshot.meta.snapshot_id!r} at {directory}"
        )
    return snapshot


def _prepare_context(
    request: ExplorerRequest,
    search_terms: list[str],
    *,
    snapshot: SchemaSnapshot | None = None,
    catalog: PublishedCatalogSnapshot | None = None,
) -> ExplorerContext:
    effective = sorted({t.strip() for t in request.effective_tables if t.strip()})
    tool_context = build_tool_context(
        effective_tables=effective,
        snapshot=snapshot,
        catalog=catalog,
    )
    merge_state = new_merge_state(tool_context.snapshot_id)
    inject_table_index(
        merge_state,
        effective,
        table_index=tool_context.table_index,
    )
    return ExplorerContext(
        tool_context=tool_context,
        merge_state=merge_state,
        budgets=request.budgets,
        structured_intent=request.structured_intent,
        question=request.question,
        search_terms=search_terms,
    )


async def _resolve_catalog(
    request: ExplorerRequest,
    db,
    *,
    pinned_catalog: PublishedCatalogSnapshot | None = None,
) -> PublishedCatalogSnapshot | None:
    if request.catalog_source != "metakb":
        return None
    if pinned_catalog is not None:
        return validate_pinned_catalog(pinned_catalog, request)

    if db is None:
        raise ValueError("run_explorer requires db session for MetaKB catalog reads")

    _readiness, catalog = await resolve_snapshot(
        db,
        company_code=request.company_code,
        connection_id=request.connection_id,
        effective_tables=request.effective_tables,
    )
    if catalog is None:
        raise ValueError("MetaKB catalog is not ready for this connection")
    return validate_pinned_catalog(catalog, request)


def bootstrap_searches(
    context: ExplorerContext,
    terms: list[str],
    *,
    max_terms: int | None = None,
) -> int:
    """Run search_schema for top terms; MERGE results. No LLM."""
    cap = max_terms if max_terms is not None else context.budgets.bootstrap_search_count
    executed = 0

    for term in terms[:cap]:
        if not term or len(term) < 2:
            continue
        response = search_schema(term, context.tool_context, register_fingerprint=False)
        context.search_call_count += 1
        if response.ok:
            apply_merge_after_tool(
                context.merge_state,
                "search_schema",
                response,
                table_index=context.tool_context.table_index,
                effective_tables=context.tool_context.effective_tables,
                structured_intent=context.structured_intent,
            )
            executed += 1

    context.bootstrap_done = True
    return executed


def bootstrap_metakb_discovery(
    context: ExplorerContext,
    request: ExplorerRequest,
    terms: list[str],
    *,
    max_searches: int | None = None,
    max_reads: int | None = None,
) -> tuple[int, int]:
    """Deterministic MetaKB pre-discovery: search terms then read index/search hits."""
    search_cap = (
        max_searches
        if max_searches is not None
        else simple_nlsql_settings.SIMPLE_NLSQL_METAKB_BOOTSTRAP_SEARCH_COUNT
    )
    read_cap = (
        max_reads
        if max_reads is not None
        else simple_nlsql_settings.SIMPLE_NLSQL_METAKB_BOOTSTRAP_READ_COUNT
    )

    search_count = bootstrap_searches(context, terms, max_terms=search_cap)

    unread = list_unread_candidates(
        merge_state=context.merge_state,
        effective_tables=context.tool_context.effective_tables,
        question=request.question,
        search_terms=terms,
    )
    read_count = 0
    for item in unread[:read_cap]:
        response = read_schema(item.table, context.tool_context)
        context.read_call_count += 1
        if not response.ok:
            continue
        apply_merge_after_tool(
            context.merge_state,
            "read_schema",
            response,
            table_index=context.tool_context.table_index,
            effective_tables=context.tool_context.effective_tables,
            structured_intent=context.structured_intent,
        )
        read_count += 1

    context.bootstrap_done = True
    return search_count, read_count


def _initial_agent_state(
    request: ExplorerRequest,
    search_terms: list[str],
    *,
    effective_tables: list[str] | None = None,
    table_index: dict | None = None,
) -> ExplorerState:
    effective = effective_tables if effective_tables is not None else list(request.effective_tables)
    return ExplorerState(
        messages=[
            HumanMessage(
                content=format_table_index_message(
                    effective,
                    request.question,
                    table_index=table_index,
                )
            )
        ],
        question=request.question,
        phase="TRACE",
        search_terms=search_terms,
        action_fingerprints=[],
        zero_gain_streak=0,
        model_call_count=0,
        search_call_count=0,
        read_call_count=0,
        first_read_done=False,
        bootstrap_done=False,
        budget_exhausted=False,
        last_information_gain=-1,
        pivot_injected=False,
        decision_summaries=[],
        phase_switches=0,
    )


async def run_explorer(
    request: ExplorerRequest,
    *,
    snapshot_dir: Path | None = None,
    snapshot: SchemaSnapshot | None = None,
    catalog: PublishedCatalogSnapshot | None = None,
    db=None,
) -> ExplorerResult:
    """Public API: run the bounded schema explorer and return a typed result."""
    started = time.monotonic()
    stats = ExplorerStats()
    context: ExplorerContext | None = None
    search_terms = list(request.search_terms)
    bootstrap_count = 0
    initial_state: ExplorerState | None = None

    try:
        resolved_catalog: PublishedCatalogSnapshot | None = None
        if request.catalog_source == "metakb":
            resolved_catalog = await _resolve_catalog(
                request,
                db,
                pinned_catalog=catalog,
            )
        else:
            snapshot = snapshot or _resolve_snapshot(request, snapshot_dir)
            if snapshot.meta.snapshot_id != request.snapshot_id:
                raise ValueError(
                    f"Snapshot id mismatch: request={request.snapshot_id!r} "
                    f"provided={snapshot.meta.snapshot_id!r}"
                )
        if not search_terms:
            search_terms = await expand_search_terms(request.question)

        context = _prepare_context(
            request,
            search_terms,
            snapshot=snapshot,
            catalog=resolved_catalog,
        )
        if request.catalog_source == "metakb":
            bootstrap_count, _bootstrap_reads = bootstrap_metakb_discovery(
                context,
                request,
                search_terms,
            )
        elif request.budgets.bootstrap_search_count > 0:
            bootstrap_count = bootstrap_searches(context, search_terms)
        else:
            context.bootstrap_done = True
        agent = build_explorer_agent(budgets=request.budgets)
        initial_state = _initial_agent_state(
            request,
            search_terms,
            effective_tables=context.tool_context.effective_tables,
            table_index=context.tool_context.table_index,
        )
        initial_state["bootstrap_done"] = True

        final_state = await _invoke_explorer_agent(
            agent,
            initial_state,
            context,
            recursion_limit=request.budgets.recursion_limit,
        )

        stats.model_calls = int(final_state.get("model_call_count") or 0)
        stats.search_calls = context.search_call_count
        stats.read_calls = context.read_call_count
        stats.bootstrap_search_count = bootstrap_count
        stats.zero_gain_streak_max = int(final_state.get("zero_gain_streak") or 0)
        stats.phase_switches = int(final_state.get("phase_switches") or 0)
        stats.gain_events = context.gain_events
        stats.trace_model_calls = context.trace_model_calls
        stats.duration_ms = int((time.monotonic() - started) * 1000)

        if stats.model_calls >= request.budgets.max_model_calls:
            final_state["budget_exhausted"] = True

        final_state["action_fingerprints"] = sorted(context.action_fingerprints)

        return build_explorer_result(
            state=final_state,
            merge_state=context.merge_state,
            request=request,
            stats=stats,
            search_terms=search_terms,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("run_explorer failed")
        if context is not None:
            return result_from_explorer_failure(
                exc=exc,
                context=context,
                request=request,
                search_terms=search_terms,
                state=initial_state,
                started=started,
                bootstrap_count=bootstrap_count,
            )
        stats.duration_ms = int((time.monotonic() - started) * 1000)
        return ExplorerResult(
            outcome="error",
            snapshot_id=request.snapshot_id,
            stats=stats,
            search_terms=search_terms,
            error_message=str(exc),
        )
