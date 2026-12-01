"""Planner node — decides the minimal list of KB investigation tool calls.

Intent analysis is done by `intent_analyzer_node` BEFORE this runs.
Table grounding is done by `table_grounder_node` AFTER this runs.

This node ONLY plans the supporting KB lookups (schema, joins, metrics,
constraints, mandatory filters) needed for context assembly and SQL generation.
It never analyses intent and never picks tables.
"""
import asyncio
import logging
from langchain_core.callbacks.manager import adispatch_custom_event
from pydantic import BaseModel, Field

from nlsql.agent_core.state import SQLAgentState
from nlsql.agent_core.kb_types import PlanStep, PlanStepSpec
from nlsql.agent_core.tool_registry import VALID_TOOL_NAMES
from nlsql.agent_core.prompts import PLANNER_PROMPT
from services.llm_provider import get_llm

_log = logging.getLogger("nlsql.agent_core.nodes.planner")

MAX_PLAN_STEPS = 12

# Mandatory tools that must always appear in the plan. These populate the
# context-assembler sections the SQL generator relies on:
#   - kb_schema_fetch         → DDL (SCHEMA section)
#   - kb_column_fetch         → column intelligence for grounded tables
#                               (COLUMN INTELLIGENCE section)
#   - kb_join_discovery       → join paths (JOIN PATHS section) + required for
#                               mandatory-filter cross-table joins
#   - kb_metric_lookup        → named metric definitions (METRICS section)
#   - kb_constraint_lookup    → table-scoped constraints (CONSTRAINTS section)
#   - kb_derived_logic_lookup → CASE WHEN expressions (DERIVED LOGIC section)
#   - kb_business_rule_lookup → global governance filters
#   - kb_mandatory_filter_lookup → non-negotiable business filters
#
# All KB lookups run in parallel-safe batches inside dynamic_executor, so the
# marginal cost of scheduling them all is ~one extra Qdrant round-trip.
# Skipping any of them causes the downstream context to drop a whole section.
_REQUIRED_TOOLS = {
    "kb_schema_fetch",
    "kb_column_fetch",
    "kb_join_discovery",
    "kb_metric_lookup",
    "kb_constraint_lookup",
    "kb_derived_logic_lookup",
    "kb_business_rule_lookup",
    "kb_mandatory_filter_lookup",
}

# Default fallback plan when LLM fails. Covers the same required tool set.
_DEFAULT_STEPS = [
    ("kb_schema_fetch",            "Fetch schema for grounded tables",           ""),
    ("kb_column_fetch",            "Load column intelligence for grounded tables", ""),
    ("kb_join_discovery",          "Find join paths between grounded tables",    ""),
    ("kb_metric_lookup",           "Look up business metric definitions",        ""),
    ("kb_constraint_lookup",       "Find applicable constraints and value rules", ""),
    ("kb_derived_logic_lookup",    "Check for computed column definitions",      ""),
    ("kb_business_rule_lookup",    "Load global business rules and governance",  ""),
    ("kb_mandatory_filter_lookup", "Get non-negotiable business filters",        ""),
]

# Priority order for step sorting (lower = runs first). Foundation tools
# (schema_fetch, column_fetch) MUST precede tools that need grounded-table DDL
# or columns (joins, metrics, constraints). mandatory_filter_lookup runs LAST
# so it can scope filters using the kb_joins it just gathered.
_STEP_PRIORITY = {
    "kb_table_search":            0,   # only injected by reflector/validator
    "kb_column_search":           1,
    "kb_schema_fetch":            2,
    "kb_column_fetch":            2,
    "kb_join_discovery":          3,
    "kb_metric_lookup":           4,
    "kb_constraint_lookup":       4,
    "kb_derived_logic_lookup":    4,
    "kb_business_rule_lookup":    4,
    "schema_graph_analysis":      4,
    "kb_mandatory_filter_lookup": 5,
}


# Human-readable descriptions for auto-injected mandatory tools
_INJECT_DESCRIPTIONS = {
    "kb_schema_fetch":            ("Fetch schema for grounded tables", "Required before SQL generation"),
    "kb_column_fetch":            ("Load column intelligence for grounded tables", "Required for COLUMN INTELLIGENCE context"),
    "kb_join_discovery":          ("Find join paths between grounded tables", "Required for multi-table filters and joins"),
    "kb_metric_lookup":           ("Look up business metric definitions", "Required for accurate aggregation"),
    "kb_constraint_lookup":       ("Find applicable constraints and value rules", "Required for valid value domains"),
    "kb_derived_logic_lookup":    ("Check for computed column definitions", "Required for derived/calculated values"),
    "kb_business_rule_lookup":    ("Load global business rules and governance", "Required for governance enforcement"),
    "kb_mandatory_filter_lookup": ("Retrieve non-negotiable business filters", "Always required for data governance"),
}


_PLANNER_COT_SYSTEM_PROMPT = (
    "You are planning a database investigation for a NL-to-SQL system. "
    "Think aloud in 3-5 natural sentences: What KB lookups does this query need and why? "
    "Which metrics, joins, or business rules are specifically relevant? "
    "Are there any tricky aspects (derived logic, mandatory filters, multi-table joins)? "
    "Write flowing prose — your reasoning is shown live to the user. "
    "Do NOT output JSON, bullet lists, or tool names."
)


class PlanOnly(BaseModel):
    """Structured output for the planner — steps only, no intent."""
    steps: list[PlanStepSpec] = Field(default_factory=list)


def _steps_to_plan(step_specs, start_id: int = 0) -> list[PlanStep]:
    """Convert PlanStepSpec objects (or tuples) to PlanStep dicts."""
    result: list[PlanStep] = []
    for i, spec in enumerate(step_specs):
        if isinstance(spec, tuple):
            tool_name, description, search_query = spec
            reasoning = ""
        else:
            tool_name = spec.tool_name
            description = spec.description
            search_query = spec.search_query
            reasoning = spec.reasoning
        result.append({
            "step_id": start_id + i,
            "tool_name": tool_name,
            "description": description,
            "search_query": search_query,
            "reasoning": reasoning,
            "status": "pending",
            "result_summary": "",
        })
    return result


def _format_intent(intent: dict, intent_class: dict) -> str:
    return (
        f"Intent summary: {intent.get('intent_summary', '')}\n"
        f"Metric: {intent.get('metric', '')}\n"
        f"Dimensions: {', '.join(intent.get('dimensions', []))}\n"
        f"Filters: {', '.join(intent.get('filters', []))}\n"
        f"Time range: {intent.get('time_range', '')}\n"
        f"Key entities: {', '.join(intent.get('key_entities', []))}\n"
        f"Complexity: {intent.get('complexity', 'moderate')}\n"
        f"is_aggregation={intent_class.get('is_aggregation', False)}, "
        f"is_temporal={intent_class.get('is_temporal', False)}, "
        f"is_join_heavy={intent_class.get('is_join_heavy', False)}, "
        f"needs_business_rules={intent_class.get('needs_business_rules', True)}, "
        f"needs_derived_logic={intent_class.get('needs_derived_logic', False)}"
    )


async def planner_node(state: SQLAgentState) -> dict:
    """Generate a KB investigation plan from the pre-analysed intent."""
    query = state["query"]
    structured_intent = state.get("structured_intent") or {}
    intent_classification = state.get("intent_classification") or {}

    planner_input = f"""User Query: {query}

Pre-analysed intent:
{_format_intent(structured_intent, intent_classification)}

Grounded tables so far: {state.get('grounded_tables', [])}

Generate the minimal ordered list of KB tool calls needed before SQL generation."""

    dynamic_plan: list[PlanStep] = []

    # ── Phase 1: Stream chain-of-thought reasoning ────────────────────────────
    chain_of_thought = ""
    try:
        await adispatch_custom_event("planner_reasoning_start", {})
        cot_messages = [
            {"role": "system", "content": _PLANNER_COT_SYSTEM_PROMPT},
            {"role": "user", "content": planner_input},
        ]
        async for chunk in get_llm().astream(cot_messages):
            content = getattr(chunk, "content", "") or ""
            if content:
                chain_of_thought += content
                await adispatch_custom_event("planner_reasoning_token", {"content": content})
                await asyncio.sleep(0)
    except Exception as e:
        _log.warning(f"[planner] CoT streaming failed: {e}")
        chain_of_thought = ""

    # ── Phase 2: Structured plan output ──────────────────────────────────────
    try:
        messages = [
            {"role": "system", "content": PLANNER_PROMPT},
            {"role": "user", "content": planner_input},
        ]
        if chain_of_thought:
            messages.append({
                "role": "assistant",
                "content": f"My reasoning: {chain_of_thought}\n\nNow I'll output the structured plan:",
            })
        planner_llm = get_llm().with_structured_output(PlanOnly, method="function_calling")
        plan_output: PlanOnly = await planner_llm.ainvoke(messages)

        raw_steps = plan_output.steps or []
        valid_steps = [s for s in raw_steps if s.tool_name in VALID_TOOL_NAMES]
        if len(valid_steps) != len(raw_steps):
            invalid = [s.tool_name for s in raw_steps if s.tool_name not in VALID_TOOL_NAMES]
            _log.warning(f"[planner] Dropping unknown tools: {invalid}")

        # Enforce mandatory tools — the context_assembler's sections each
        # depend on a specific tool having run. Auto-inject any the LLM omitted.
        present_tools = {s.tool_name for s in valid_steps}
        missing = _REQUIRED_TOOLS - present_tools
        if missing:
            _log.info(f"[planner] Injecting missing mandatory tools: {sorted(missing)}")
            for required in sorted(missing):
                desc, reason = _INJECT_DESCRIPTIONS.get(
                    required, (f"Run {required}", "Required by planner policy")
                )
                # Most mandatory tools don't need a specific search query — they
                # operate on the grounded tables or accept the raw query.
                search_query = ""
                if required in ("kb_metric_lookup", "kb_constraint_lookup",
                                 "kb_derived_logic_lookup", "kb_business_rule_lookup"):
                    search_query = (
                        (structured_intent.get("metric") or "").strip()
                        or query
                    )
                valid_steps.append(PlanStepSpec(
                    tool_name=required,
                    description=desc,
                    search_query=search_query,
                    reasoning=reason,
                ))

        # Enforce correct step ordering (foundation tools must precede dependent tools)
        valid_steps.sort(key=lambda s: _STEP_PRIORITY.get(s.tool_name, 9))

        if len(valid_steps) > MAX_PLAN_STEPS:
            _log.warning(f"[planner] Capping plan from {len(valid_steps)} to {MAX_PLAN_STEPS} steps")
            valid_steps = valid_steps[:MAX_PLAN_STEPS]

        if not valid_steps:
            _log.warning("[planner] LLM returned no valid steps — using default plan")
            dynamic_plan = _steps_to_plan(_DEFAULT_STEPS)
        else:
            dynamic_plan = _steps_to_plan(valid_steps)

    except Exception as e:
        _log.error(f"[planner] Structured plan call failed: {e} — using default plan")
        dynamic_plan = _steps_to_plan(_DEFAULT_STEPS)

    # Emit the full plan to the frontend before execution
    await adispatch_custom_event("plan_ready", {
        "steps": [
            {
                "step_id": s["step_id"],
                "tool_name": s["tool_name"],
                "description": s["description"],
                "reasoning": s["reasoning"],
            }
            for s in dynamic_plan
        ],
        "total_steps": len(dynamic_plan),
        "complexity": structured_intent.get("complexity", "moderate"),
    })

    _log.info(
        f"[planner] Plan ready: {len(dynamic_plan)} steps, "
        f"tools={[s['tool_name'] for s in dynamic_plan]}"
    )

    return {
        "dynamic_plan": dynamic_plan,
        "current_step_index": 0,
        "reflection_count": 0,
        "replan_count": 0,
    }
