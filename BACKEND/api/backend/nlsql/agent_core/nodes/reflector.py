"""Reflector node — self-critiques gathered context and adds targeted steps if gaps found.

Runs after all planned steps complete. Checks for specific gaps and surgically
injects new steps if needed. Budget: MAX_REFLECTIONS = 2.
"""
import logging
import re
from langchain_core.callbacks.manager import adispatch_custom_event
from langgraph.types import Command

from nlsql.agent_core.state import SQLAgentState
from nlsql.agent_core.kb_types import ReflectionDecision, PlanStep, PlanStepSpec
from nlsql.agent_core.prompts import REFLECTOR_PROMPT
from services.large_db_planning import normalize_tokens
from services.llm_provider import get_llm_lite

_log = logging.getLogger("nlsql.agent_core.nodes.reflector")

MAX_REFLECTIONS = 2


def _has_metric_column_fit(structured_intent: dict, column_map: dict) -> bool:
    """Check whether any grounded column's name shares tokens with the intent metric.

    Cheap lexical check that acts as a safety net for the reflector short-circuit:
    if the metric is "opportunity count" but no grounded column contains tokens
    like opportunity/opp/proposal, the reflector should invoke its LLM path
    instead of blindly proceeding.
    """
    if not column_map:
        # Column map not yet parsed (schema DDL may still be present — the
        # context_assembler re-parses it downstream). Without columns to
        # compare against, skip this safety-net check and assume fit.
        return True
    metric = (structured_intent or {}).get("metric", "") or ""
    entities = " ".join((structured_intent or {}).get("key_entities", []) or [])
    query_tokens = set(normalize_tokens(metric + " " + entities))
    # Ignore overly generic tokens that would false-positive the check
    query_tokens -= {
        "count", "total", "sum", "avg", "average", "number", "records", "record",
        "distinct", "all", "data", "value", "values", "amount",
    }
    if not query_tokens:
        # Nothing meaningful to match against — skip the check (assume fit)
        return True

    for cols in column_map.values():
        for col in cols:
            col_tokens = set(normalize_tokens(col.replace("_", " ")))
            if col_tokens & query_tokens:
                return True
    return False


def _gap_hint_to_search_query(gap_hint: str) -> str:
    """Extract useful entity/business terms from a context_assembler gap hint."""
    if not gap_hint:
        return ""
    # Prefer quoted phrases ("opportunities created", 'proposals table')
    quoted = re.findall(r"[\"']([a-zA-Z][\w\s]{2,40})[\"']", gap_hint)
    if quoted:
        return " ".join(quoted[:3])
    # Fall back to the first 200 chars of the hint stripped down to word tokens
    words = re.findall(r"[a-zA-Z][a-zA-Z0-9_]{2,}", gap_hint)
    # Skip stop-phrase tokens
    stop = {"METRIC", "NOT", "FOUND", "cannot", "confidently", "mapped", "column", "columns", "grounded", "tables", "table", "none"}
    kept = [w for w in words if w not in stop][:12]
    return " ".join(kept)


def _build_scratchpad_summary(scratchpad: list[dict]) -> str:
    """Produce a compact summary: tool execution counts + last 3 result snippets."""
    tool_counts: dict[str, int] = {}
    for entry in scratchpad:
        tool = entry.get("step", "?").replace("tool:", "")
        tool_counts[tool] = tool_counts.get(tool, 0) + 1

    count_lines = [f"  - {tool}: {count} call(s)" for tool, count in tool_counts.items()]
    summary_lines = [
        f"  - {s.get('step', '?')}: {s.get('result_summary', '')[:120]}"
        for s in scratchpad[-3:]
    ]

    parts = ["Tools executed:"] + count_lines
    if summary_lines:
        parts += ["", "Recent results:"] + summary_lines
    return "\n".join(parts)


def _steps_from_specs(specs, start_id: int) -> list[PlanStep]:
    result: list[PlanStep] = []
    for i, spec in enumerate(specs):
        result.append({
            "step_id": start_id + i,
            "tool_name": spec.tool_name,
            "description": spec.description,
            "search_query": spec.search_query,
            "reasoning": spec.reasoning,
            "status": "pending",
            "result_summary": "",
        })
    return result


async def reflector_node(state: SQLAgentState) -> Command:
    """Evaluate context quality and optionally add targeted investigation steps."""
    reflection_count = state.get("reflection_count", 0)
    dynamic_plan = state.get("dynamic_plan", [])
    current_index = state.get("current_step_index", 0)

    # Budget hard stop — no LLM call
    if reflection_count >= MAX_REFLECTIONS:
        _log.info(f"[reflector] Budget exhausted (reflection_count={reflection_count}) — proceeding")
        await adispatch_custom_event("reflection_decision", {
            "action": "proceed",
            "gaps": "Reflection budget reached — proceeding with available context",
            "added_steps": [],
        })
        return Command(goto="context_assembler")

    grounded_tables = state.get("grounded_tables", [])
    schema_ddl = state.get("schema_ddl", "")
    kb_metrics = state.get("kb_metrics", [])
    kb_joins = state.get("kb_joins", [])
    mandatory_filters = state.get("mandatory_filters", [])
    structured_intent = state.get("structured_intent") or {}
    intent_class = state.get("intent_classification") or {}
    scratchpad = state.get("scratchpad", [])
    column_map = state.get("column_map") or {}
    gap_hint = (state.get("context_gap_hint") or "").strip()

    await adispatch_custom_event("reflection_start", {"iteration": reflection_count + 1})

    # ── Fast path: context_assembler flagged a metric gap ───────────────────
    # If we were routed here by context_assembler with a gap_hint, we need
    # to re-ground the tables. First attempt: route to the dedicated
    # table_grounder_node (single source of truth for grounding). If the
    # grounder already ran a second time without success, fall back to
    # injecting a kb_table_search step into the executor plan so we still
    # make progress inside this reflection budget.
    if gap_hint:
        grounding_attempts = state.get("grounding_attempts", 0)
        if grounding_attempts < 2:
            _log.info(
                f"[reflector] Gap-hint path: routing back to table_grounder "
                f"(grounding_attempts={grounding_attempts}). Hint: {gap_hint[:120]}"
            )
            await adispatch_custom_event("reflection_decision", {
                "action": "re_ground",
                "gaps": f"Metric gap: {gap_hint[:200]}",
                "added_steps": [],
            })
            return Command(
                update={
                    "reflection_count": reflection_count + 1,
                    "context_gap_hint": "",
                },
                goto="table_grounder",
            )

        # Grounder already ran twice — fall back to executor-side re-grounding.
        search_query = _gap_hint_to_search_query(gap_hint) or state.get("query", "")
        new_steps = [
            PlanStepSpec(
                tool_name="kb_table_search",
                description=f"Re-ground tables using gap hint: {search_query[:80]}",
                search_query=search_query,
                reasoning=f"Context assembler flagged metric gap: {gap_hint[:200]}",
            ),
            PlanStepSpec(
                tool_name="kb_schema_fetch",
                description="Fetch schema for newly grounded tables",
                search_query="",
                reasoning="Required after re-grounding to refresh column_map",
            ),
            PlanStepSpec(
                tool_name="kb_mandatory_filter_lookup",
                description="Re-fetch mandatory filters for new tables",
                search_query="",
                reasoning="Refresh governance filters after table change",
            ),
        ]
        new_plan_steps = _steps_from_specs(new_steps, start_id=len(dynamic_plan))
        updated_plan = list(dynamic_plan) + new_plan_steps
        _log.info(
            f"[reflector] Executor-side re-grounding: adding {len(new_plan_steps)} step(s). "
            f"Hint: {gap_hint[:120]}"
        )
        await adispatch_custom_event("reflection_decision", {
            "action": "add_steps",
            "gaps": f"Metric gap: {gap_hint[:200]}",
            "added_steps": [
                {"step_id": s["step_id"], "tool_name": s["tool_name"], "description": s["description"]}
                for s in new_plan_steps
            ],
        })
        return Command(
            update={
                "dynamic_plan": updated_plan,
                "current_step_index": len(dynamic_plan),
                "reflection_count": reflection_count + 1,
                "context_gap_hint": "",
            },
            goto="dynamic_executor",
        )

    # ── Quick short-circuit: tables + schema + metric-fit → proceed ─────────
    if grounded_tables and schema_ddl:
        is_aggregation = bool(intent_class.get("is_aggregation", False))
        is_join_heavy = bool(intent_class.get("is_join_heavy", False))
        has_metrics = len(kb_metrics) > 0
        has_joins = len(kb_joins) > 0
        # P5: check that at least one grounded column shares tokens with the
        # intent metric. Catches "grounded 9 sales_* tables for an opportunity
        # query" style regressions before synthesis.
        metric_fits = _has_metric_column_fit(structured_intent, column_map)

        obvious_gaps = (
            (is_aggregation and not has_metrics) or
            (is_join_heavy and not has_joins) or
            (not metric_fits)
        )
        if not obvious_gaps:
            _log.info(
                "[reflector] Short-circuit proceed: tables + schema present, "
                "metric fits column_map, no obvious gaps"
            )
            await adispatch_custom_event("reflection_decision", {
                "action": "proceed",
                "gaps": "",
                "added_steps": [],
            })
            return Command(goto="context_assembler")
        if not metric_fits:
            _log.info(
                f"[reflector] Metric-fit check failed: intent.metric="
                f"{structured_intent.get('metric', '?')!r} vs grounded tables "
                f"{grounded_tables} — invoking LLM reflector"
            )

    # Build compact context summary for LLM (tool counts + last 3 result snippets)
    steps_summary = _build_scratchpad_summary(scratchpad)

    reflection_input = f"""INVESTIGATION SUMMARY:

Grounded tables: {grounded_tables if grounded_tables else "NONE FOUND"}
Schema DDL available: {"YES" if schema_ddl else "NO"}
KB metrics found: {len(kb_metrics)}
KB joins found: {len(kb_joins)}
Mandatory filters found: {len(mandatory_filters)}

User intent:
  Summary: {structured_intent.get("intent_summary", "?")}
  Metric: {structured_intent.get("metric", "?")}
  Complexity: {structured_intent.get("complexity", "?")}
  is_aggregation: {intent_class.get("is_aggregation", False)}
  is_join_heavy: {intent_class.get("is_join_heavy", False)}
  needs_business_rules: {intent_class.get("needs_business_rules", True)}

This is reflection iteration {reflection_count + 1} of {MAX_REFLECTIONS}.

Steps completed:
{steps_summary if steps_summary else "None recorded"}

Based on this, determine if context is sufficient for SQL generation or if specific gaps need targeted follow-up."""

    try:
        decision_llm = get_llm_lite().with_structured_output(ReflectionDecision, method="function_calling")
        decision: ReflectionDecision = await decision_llm.ainvoke([
            {"role": "system", "content": REFLECTOR_PROMPT},
            {"role": "user", "content": reflection_input},
        ])
    except Exception as e:
        _log.error(f"[reflector] LLM call failed: {e} — defaulting to proceed")
        decision = ReflectionDecision(action="proceed")

    if decision.action == "add_steps" and decision.new_steps:
        new_plan_steps = _steps_from_specs(decision.new_steps, start_id=len(dynamic_plan))
        updated_plan = list(dynamic_plan) + new_plan_steps

        _log.info(
            f"[reflector] Adding {len(new_plan_steps)} step(s). "
            f"Gaps: {decision.gaps_found[:200]}"
        )

        await adispatch_custom_event("reflection_decision", {
            "action": "add_steps",
            "gaps": decision.gaps_found,
            "added_steps": [
                {"step_id": s["step_id"], "tool_name": s["tool_name"], "description": s["description"]}
                for s in new_plan_steps
            ],
        })

        return Command(
            update={
                "dynamic_plan": updated_plan,
                "reflection_count": reflection_count + 1,
                # current_step_index already equals old len(dynamic_plan)
                # which is exactly the index of the first new step — no change needed
            },
            goto="dynamic_executor",
        )

    # Proceed to context assembly
    _log.info("[reflector] Context sufficient — proceeding to context_assembler")
    await adispatch_custom_event("reflection_decision", {
        "action": "proceed",
        "gaps": decision.gaps_found,
        "added_steps": [],
    })
    return Command(goto="context_assembler")
