"""Plan generator node — produces business_plan_markdown + pending_plan in a single LLM call.

The generated plan is written to pending_plan ONLY. dynamic_plan is left untouched
until plan_approval_agent activates it. This is the structural guard that ensures
the executor never starts running an unapproved plan.

On revision pass: receives plan_feedback (user's edit comment), prior
business_plan_markdown, and prior pending_plan steps. Re-generates both
markdown and steps together so they stay in sync. Also fills plan_changes_summary.

Error handling: if the LLM call fails, re-presents the last valid pending_plan
with a plan_generation_error SSE event rather than losing the session.
"""
import logging

from langchain_core.callbacks.manager import adispatch_custom_event

from nlsql.agent_core.state import SQLAgentState
from nlsql.agent_core.kb_types import ComplexQueryPlanOutput, PlanStep
from nlsql.agent_core.prompts import PLAN_GENERATOR_PROMPT
from nlsql.agent_core.tool_registry import VALID_TOOL_NAMES
from services.llm_provider import get_llm

_log = logging.getLogger("nlsql.agent_core.nodes.plan_generator")


def _format_clarification_answers(answers: list[dict]) -> str:
    if not answers:
        return "None (user answered no questions or skipped clarification)"
    lines = []
    for a in answers:
        q = a.get("question_text", a.get("question_id", "?"))
        ans = a.get("answer", "(no answer)")
        lines.append(f"  Q: {q}\n  A: {ans}")
    return "\n".join(lines)


def _format_prior_plan(prior_steps: list[dict]) -> str:
    if not prior_steps:
        return "No prior plan."
    lines = []
    for i, s in enumerate(prior_steps, 1):
        label = s.get("plan_step_label") or s.get("description", "?")
        tool = s.get("tool_name", "?")
        lines.append(f"  {i}. {label} [{tool}]")
    return "\n".join(lines)


def _convert_to_plan_steps(steps: list, start_id: int = 0) -> list[PlanStep]:
    """Convert ComplexQueryPlanStep list to PlanStep TypedDicts for state storage."""
    result: list[PlanStep] = []
    for i, step in enumerate(steps):
        tool_name = step.tool_name if hasattr(step, "tool_name") else step.get("tool_name", "")
        if tool_name not in VALID_TOOL_NAMES:
            _log.warning(f"[plan_generator] Unknown tool in generated plan: {tool_name!r} — skipping")
            continue
        result.append({
            "step_id": start_id + i,
            "tool_name": tool_name,
            "description": step.description if hasattr(step, "description") else step.get("description", ""),
            "search_query": step.search_query if hasattr(step, "search_query") else step.get("search_query", ""),
            "reasoning": step.reasoning if hasattr(step, "reasoning") else step.get("reasoning", ""),
            "status": "pending",
            "result_summary": "",
            "plan_step_label": step.plan_step_label if hasattr(step, "plan_step_label") else step.get("plan_step_label", ""),
        })
    return result


async def plan_generator_node(state: SQLAgentState) -> dict:
    """Generate (or revise) the execution plan for a complex query."""
    query = state["query"]
    structured_intent = state.get("structured_intent") or {}
    intent_classification = state.get("intent_classification") or {}
    effective_tables = state.get("effective_tables", [])
    clarification_answers = state.get("clarification_answers") or []
    plan_feedback = state.get("plan_feedback") or ""
    plan_revision_count = state.get("plan_revision_count", 0)
    prior_plan_md = state.get("business_plan_markdown") or ""
    prior_steps = state.get("pending_plan") or []

    is_revision = bool(plan_feedback)

    await adispatch_custom_event("plan_generation_start", {
        "revision_count": plan_revision_count,
        "is_revision": is_revision,
    })

    # Build the user message
    answers_text = _format_clarification_answers(clarification_answers)
    tables_preview = ", ".join(effective_tables[:40]) + ("..." if len(effective_tables) > 40 else "")

    user_message = f"""User Query: {query}

Structured Intent:
  Metric: {structured_intent.get('metric', '(not extracted)')}
  Dimensions: {structured_intent.get('dimensions', [])}
  Filters: {structured_intent.get('filters', [])}
  Time Range: {structured_intent.get('time_range', '(none)')}
  Entities: {structured_intent.get('key_entities', [])}
  Complexity: {structured_intent.get('complexity', 'complex')}
  Summary: {structured_intent.get('intent_summary', '')}

Intent Classification:
  is_aggregation: {intent_classification.get('is_aggregation', False)}
  is_temporal: {intent_classification.get('is_temporal', False)}
  is_join_heavy: {intent_classification.get('is_join_heavy', False)}
  needs_business_rules: {intent_classification.get('needs_business_rules', True)}
  needs_derived_logic: {intent_classification.get('needs_derived_logic', False)}

Available Tables (first 40): {tables_preview}

User's Clarification Answers:
{answers_text}"""

    if is_revision:
        prior_plan_text = _format_prior_plan(prior_steps)
        user_message += f"""

--- REVISION PASS (revision #{plan_revision_count + 1}) ---
Prior Plan Steps:
{prior_plan_text}

Prior Plan Markdown:
{prior_plan_md}

User's Edit Comment:
{plan_feedback}

Please revise the plan based on the user's comment. Update BOTH business_plan_markdown AND steps together.
Fill plan_changes_summary with bullets describing what changed."""

    try:
        plan_llm = get_llm().with_structured_output(ComplexQueryPlanOutput, method="function_calling")
        output: ComplexQueryPlanOutput = await plan_llm.ainvoke([
            {"role": "system", "content": PLAN_GENERATOR_PROMPT},
            {"role": "user", "content": user_message},
        ])

        pending_plan = _convert_to_plan_steps(output.steps)

        if not pending_plan:
            raise ValueError("Plan generator returned 0 valid steps")

        _log.info(
            f"[plan_generator] Generated {len(pending_plan)} steps "
            f"(revision={plan_revision_count}, is_revision={is_revision})"
        )

        await adispatch_custom_event("plan_generation_complete", {
            "step_count": len(pending_plan),
            "revision_count": plan_revision_count,
        })

        return {
            "pending_plan": pending_plan,
            "business_plan_markdown": output.business_plan_markdown,
            "plan_changes_summary": output.plan_changes_summary or [],
            "plan_feedback": "",  # clear feedback after consuming it
        }

    except Exception as exc:
        _log.error(f"[plan_generator] LLM call failed: {exc}")
        await adispatch_custom_event("plan_generation_error", {
            "message": (
                "Plan revision failed — showing previous plan."
                if prior_plan_md
                else "Plan generation failed. Please try rephrasing your query."
            ),
        })
        # Re-present last valid plan rather than losing the session
        return {
            "pending_plan": prior_steps,
            "business_plan_markdown": prior_plan_md,
            "plan_changes_summary": ["⚠️ Plan revision failed — previous plan shown."],
            "plan_feedback": "",
        }
