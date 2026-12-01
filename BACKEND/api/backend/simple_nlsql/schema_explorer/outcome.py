"""Determine ExplorerResult outcome from final agent state (Phase 3 §10.3)."""

from __future__ import annotations

import time

from simple_nlsql.schema_explorer.completeness import compute_slot_coverage, evidence_sufficient
from simple_nlsql.schema_explorer.contracts import (
    ClarificationAsk,
    ExplorerOutcome,
    ExplorerRequest,
    ExplorerResult,
    ExplorerStats,
    RelationshipCandidate,
)
from simple_nlsql.schema_explorer.grounded_evidence import derive_grounded_evidence
from simple_nlsql.schema_explorer.merge import MergeState, render_notebook_text
from simple_nlsql.schema_explorer.message_content import clarification_text
from simple_nlsql.schema_explorer.path_selection import select_canonical_path
from simple_nlsql.schema_explorer.state import ExplorerContext, ExplorerState
from simple_nlsql.schema_explorer.unread_candidates import list_unread_candidates


def _resolve_clarification_question(
    state: ExplorerState,
    merge_state: MergeState,
) -> str | None:
    """Clarifications come only from ask_clarification (state / merge_state), not free-form prose."""
    for raw in (
        state.get("clarification_question"),
        merge_state.clarification_question,
    ):
        text = clarification_text(raw)
        if text:
            return text
    return None


def determine_outcome(
    *,
    state: ExplorerState,
    merge_state: MergeState,
    request: ExplorerRequest,
    stats: ExplorerStats,
    canonical_path: list[RelationshipCandidate] | None = None,
    search_terms: list[str] | None = None,
) -> ExplorerOutcome:
    notebook = merge_state.to_notebook()
    has_tables = bool(notebook.observed_catalog)

    clarification = _resolve_clarification_question(state, merge_state)
    if clarification:
        state["clarification_question"] = clarification
        return "clarify"

    if not has_tables:
        if state.get("error_message"):
            return "error"
        if state.get("budget_exhausted"):
            return "budget_exhausted"
        return "schema_insufficient"

    unread = list_unread_candidates(
        merge_state=merge_state,
        effective_tables=request.effective_tables,
        question=request.question,
        search_terms=list(search_terms or []),
        structured_intent=request.structured_intent,
    )
    sufficient, _block_reason = evidence_sufficient(
        notebook,
        structured_intent=request.structured_intent,
        canonical_path=list(canonical_path or []),
        question=request.question,
        unread_candidates=unread or None,
        effective_tables=request.effective_tables,
    )
    if not sufficient:
        if merge_state.grounded_evidence is not None:
            return "ready_for_sql"
        return "schema_insufficient"

    return "ready_for_sql"


def build_explorer_result(
    *,
    state: ExplorerState,
    merge_state: MergeState,
    request: ExplorerRequest,
    stats: ExplorerStats,
    search_terms: list[str],
) -> ExplorerResult:
    notebook = merge_state.to_notebook(notebook_text=render_notebook_text(merge_state))
    canonical_path = select_canonical_path(
        notebook,
        structured_intent=request.structured_intent,
        question=request.question,
    )
    merge_state.canonical_path = list(canonical_path)
    unread = list_unread_candidates(
        merge_state=merge_state,
        effective_tables=request.effective_tables,
        question=request.question,
        search_terms=search_terms,
        structured_intent=request.structured_intent,
    )
    outcome = determine_outcome(
        state=state,
        merge_state=merge_state,
        request=request,
        stats=stats,
        canonical_path=canonical_path,
        search_terms=search_terms,
    )
    slot_coverage = compute_slot_coverage(notebook, structured_intent=request.structured_intent)
    uncovered = [
        entry.value
        for entry in slot_coverage
        if entry.status == "uncovered" and entry.slot_type in {"metric", "dimension", "filter", "time", "path"}
    ]

    clarification = None
    if outcome == "clarify" and state.get("clarification_question"):
        clarification = ClarificationAsk(question=str(state["clarification_question"]))

    decision_summaries = list(state.get("decision_summaries") or [])
    for summary in merge_state.decision_summaries:
        if summary not in decision_summaries:
            decision_summaries.append(summary)

    grounded_evidence = merge_state.grounded_evidence
    if grounded_evidence is None and outcome == "ready_for_sql":
        provisional = ExplorerResult(
            outcome=outcome,
            snapshot_id=request.snapshot_id,
            observations=list(notebook.observations),
            observed_catalog=dict(notebook.observed_catalog),
            hypotheses=list(notebook.hypotheses),
            relationships=list(notebook.relationships),
            canonical_path=list(canonical_path),
            rejected_paths=list(notebook.rejected_paths),
            dangling_keys=list(notebook.dangling_keys),
            decision_summaries=decision_summaries,
        )
        grounded_evidence = derive_grounded_evidence(
            provisional,
            question=request.question,
            structured_intent=request.structured_intent,
            merge_state=merge_state,
        )

    return ExplorerResult(
        outcome=outcome,
        snapshot_id=request.snapshot_id,
        observations=list(notebook.observations),
        observed_catalog=dict(notebook.observed_catalog),
        hypotheses=list(notebook.hypotheses),
        relationships=list(notebook.relationships),
        canonical_path=list(canonical_path),
        rejected_paths=list(notebook.rejected_paths),
        uncovered_hard_slots=uncovered,
        clarification=clarification,
        fingerprints=list(state.get("action_fingerprints") or []),
        stats=stats,
        decision_summaries=decision_summaries,
        notebook_text=notebook.notebook_text,
        dangling_keys=list(notebook.dangling_keys),
        search_terms=search_terms,
        unread_candidates=[item.table for item in unread],
        error_message=state.get("error_message"),
        grounded_evidence=grounded_evidence,
    )


def result_from_explorer_failure(
    *,
    exc: Exception,
    context: ExplorerContext,
    request: ExplorerRequest,
    search_terms: list[str],
    state: ExplorerState | None = None,
    started: float,
    bootstrap_count: int = 0,
) -> ExplorerResult:
    """Build an ExplorerResult after agent failure, preserving merge_state evidence."""
    failure_state: ExplorerState = dict(state) if state else ExplorerState(messages=[])
    failure_state["error_message"] = str(exc)
    failure_state["action_fingerprints"] = sorted(context.action_fingerprints)

    stats = ExplorerStats()
    if state is not None:
        stats.model_calls = int(state.get("model_call_count") or 0)
        stats.zero_gain_streak_max = int(state.get("zero_gain_streak") or 0)
        stats.phase_switches = int(state.get("phase_switches") or 0)
    stats.search_calls = context.search_call_count
    stats.read_calls = context.read_call_count
    stats.gain_events = context.gain_events
    stats.trace_model_calls = context.trace_model_calls
    stats.bootstrap_search_count = bootstrap_count
    stats.duration_ms = int((time.monotonic() - started) * 1000)

    result = build_explorer_result(
        state=failure_state,
        merge_state=context.merge_state,
        request=request,
        stats=stats,
        search_terms=search_terms,
    )
    if not result.observed_catalog:
        return result.model_copy(update={"outcome": "error"})
    return result
