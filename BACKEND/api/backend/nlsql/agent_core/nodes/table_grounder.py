"""Table Grounder node — dedicated agent that picks the right tables.

Runs AFTER the planner and BEFORE the dynamic_executor. Owns initial table
selection so downstream executor steps (schema_fetch, join_discovery, metric
lookup, mandatory_filter_lookup) all operate on the right grounded set.

Uses the shared `grounding.ground_tables()` pipeline:
  1. Parallel KB retrieval (table hits, column signals, global mandatory filters)
  2. Priority-ordered candidate pool (mandatory primaries → KB → column signals → lexical)
  3. LLM table selector with domain reasoning
  4. High-signal gating (refuses lexical-only grounding)

On empty selection, short-circuits to `response_synthesizer` with a clean
"no relevant tables" error rather than shipping garbage downstream.
"""
import logging

from langchain_core.callbacks.manager import adispatch_custom_event
from langgraph.types import Command

from nlsql.agent_core.state import SQLAgentState
from nlsql.agent_core.grounding import ground_tables

_log = logging.getLogger("nlsql.agent_core.nodes.table_grounder")


def _derive_search_query(state: SQLAgentState) -> str:
    """Build a grounder search query from the structured intent + raw query.

    Uses the intent's metric + key_entities when available (richer than the raw
    query) and falls back to the raw query otherwise.
    """
    intent = state.get("structured_intent") or {}
    metric = (intent.get("metric") or "").strip()
    entities = [e.strip() for e in (intent.get("key_entities") or []) if e.strip()]
    parts: list[str] = []
    if metric:
        parts.append(metric)
    parts.extend(entities)
    refined = " ".join(parts).strip()
    return refined or state["query"]


async def table_grounder_node(state: SQLAgentState) -> Command:
    """Initial table grounding pass.

    Returns a Command that routes to:
      - `response_synthesizer` when no high-signal tables can be grounded
        (clean "no tables" error surfaced via eval_errors), OR
      - `dynamic_executor` with grounded_tables populated.
    """
    search_query = _derive_search_query(state)
    attempts = state.get("grounding_attempts", 0) + 1

    await adispatch_custom_event("grounding_start", {
        "search_query": search_query,
        "attempt": attempts,
    })
    _log.info(f"[table_grounder] attempt={attempts} search_query={search_query!r}")

    result = await ground_tables(state, search_query)
    grounded = result.get("grounded_tables") or []

    await adispatch_custom_event("grounding_complete", {
        "grounded_tables": grounded,
        "kb_table_hits": len(result.get("kb_tables", []) or []),
        "column_signal_hits": int(result.get("column_signal_count", 0) or 0),
        "attempt": attempts,
    })

    scratchpad_entry = {
        "step": "table_grounder",
        "step_id": -1,
        "status": "done" if grounded else "failed",
        "result_summary": (
            f"Grounded {len(grounded)} table(s): {', '.join(grounded[:4])}"
            if grounded else "No relevant tables could be grounded"
        )[:200],
    }

    # IMPORTANT: we deliberately do NOT write kb_columns here. The grounder's
    # column_signals are cross-table semantic hits used only for candidate
    # discovery; state["kb_columns"] is the canonical column-intelligence field
    # and must be populated by `kb_column_fetch` (scrolling columns for the
    # GROUNDED tables) — otherwise the context_assembler's "COLUMN INTELLIGENCE"
    # section fills with unrelated-table records.
    base_update: dict = {
        "grounding_attempts": attempts,
        "scratchpad": [scratchpad_entry],
        "kb_tables": result.get("kb_tables", []),
        "grounded_tables": grounded,
    }

    if not grounded:
        _log.warning(
            "[table_grounder] No high-signal tables grounded — short-circuiting to response_synthesizer"
        )
        base_update["eval_errors"] = state.get("eval_errors", []) + [
            "No relevant tables could be identified for this query. "
            "Please check your table selection settings or rephrase your query."
        ]
        return Command(update=base_update, goto="response_synthesizer")

    return Command(update=base_update, goto="dynamic_executor")
