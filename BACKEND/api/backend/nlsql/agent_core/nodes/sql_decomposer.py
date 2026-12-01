"""SQL Decomposer node — skeleton-first CTE blueprint for complex queries.

Runs between context_assembler and sql_generator.
- Simple queries: immediate pass-through (zero LLM overhead)
- Complex queries: calls get_llm_lite() to produce a CTE blueprint and
  appends it to assembled_context under an "=== SQL DECOMPOSITION PLAN ==="
  header that sql_generator reads as a strict scaffold.
"""
import logging

from langchain_core.callbacks.manager import adispatch_custom_event

from nlsql.agent_core.state import SQLAgentState
from nlsql.agent_core.prompts import SQL_DECOMPOSER_PROMPT
from services.llm_provider import get_llm_lite

_log = logging.getLogger("nlsql.agent_core.nodes.sql_decomposer")


def _needs_decomposition(state: SQLAgentState) -> bool:
    ic = state.get("intent_classification") or {}
    intent = state.get("structured_intent") or {}
    return bool(
        ic.get("is_join_heavy")
        or (ic.get("is_aggregation") and ic.get("is_temporal"))
        or intent.get("complexity") == "complex"
    )


async def sql_decomposer_node(state: SQLAgentState) -> dict:
    """Generate a CTE blueprint for complex queries; pass through for simple ones."""
    if not _needs_decomposition(state):
        _log.info("[sql_decomposer] Simple query — skipping decomposition")
        return {"sql_technical_plan": ""}

    assembled_context = state.get("assembled_context", "")
    query = state.get("query", "")

    _log.info(f"[sql_decomposer] Complex query detected — generating CTE blueprint for: {query!r}")
    await adispatch_custom_event("sql_decomposer_start", {
        "message": "Breaking down the query into smaller, manageable steps...",
        "title":   "Breaking down the query...",
        "phase":   "context",
        "icon":    "git-branch",
        "status":  "running",
    })

    # Build a slim context — only structural info needed to plan CTEs.
    # Use state["schema_ddl"] (grounded tables only; context_assembler's join/enrichment
    # DDL additions are local variables and never written back to state).
    schema_ddl  = state.get("schema_ddl", "")
    kb_joins    = state.get("kb_joins", [])
    kb_metrics  = state.get("kb_metrics", [])
    sql_dialect = state.get("sql_dialect", "")
    db_type     = state.get("db_type", "")

    join_lines = "\n".join(
        f"JOIN {j['right_table']} ON {j['join_sql']}" for j in kb_joins
    ) or "(none)"
    def _metric_line(m: dict) -> str:
        expr = m.get("formula") or m.get("column", "")
        biz_ctx = (m.get("business_context") or "").strip()
        line = f"METRIC {m['metric_name']}: {expr}"
        if biz_ctx:
            line += f"  (RULES: {biz_ctx})"
        return line

    metric_lines = "\n".join(_metric_line(m) for m in kb_metrics) or "(none)"

    slim_context = (
        f"=== SCHEMA (grounded tables only) ===\n{schema_ddl}\n\n"
        f"=== JOIN PATHS ===\n{join_lines}\n\n"
        f"=== METRICS ===\n{metric_lines}\n\n"
        f"=== DIALECT ===\n{sql_dialect}  (DB: {db_type})"
    )

    user_message = f"""User Query: {query}

{slim_context}

Generate a CTE decomposition plan for this query following the format in your instructions."""

    plan_text: str = ""
    try:
        decomposer_llm = get_llm_lite()
        response = await decomposer_llm.ainvoke([
            {"role": "system", "content": SQL_DECOMPOSER_PROMPT},
            {"role": "user", "content": user_message},
        ])
        plan_text = response.content if hasattr(response, "content") else str(response)
        _log.info(f"[sql_decomposer] Generated plan ({len(plan_text)} chars)")
    except Exception as e:
        _log.error(f"[sql_decomposer] LLM call failed: {e} — proceeding without decomposition plan")
        return {"sql_technical_plan": ""}

    if not plan_text.strip():
        _log.warning("[sql_decomposer] LLM returned empty plan — proceeding without decomposition")
        return {"sql_technical_plan": ""}

    # Inject CTE blueprint into assembled_context so sql_generator sees it
    augmented_context = (
        assembled_context
        + "\n\n=== SQL DECOMPOSITION PLAN ===\n"
        + plan_text.strip()
        + "\n"
    )

    return {
        "sql_technical_plan": plan_text.strip(),
        "assembled_context": augmented_context,
    }
