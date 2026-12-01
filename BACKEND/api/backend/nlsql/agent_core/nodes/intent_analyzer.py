"""Intent Analyzer node — first stage of the NL-to-SQL pipeline.

Dedicated agent that understands what the user is asking BEFORE any planning
or grounding work. Produces:
  - `chain_of_thought` (streamed live to UI)
  - `structured_intent` (metric, dimensions, filters, time_range, entities)
  - `intent_classification` (aggregation / temporal / join-heavy flags)
  - Optional clarification routing

This node does NOT decide which tools to call and does NOT pick tables.
The planner + table_grounder run right after it.
"""
import asyncio
import logging

from langchain_core.callbacks.manager import adispatch_custom_event

from nlsql.agent_core.conversational import classify_conversation_route
from nlsql.agent_core.kb_adapter import KBAdapter
from nlsql.agent_core.state import SQLAgentState
from nlsql.agent_core.kb_types import (
    DEFAULT_INTENT,
    IntentAnalysis,
)
from nlsql.agent_core.prompts import INTENT_ANALYSIS_PROMPT
from services.large_db_planning import rank_table_names_for_query
from services.llm_provider import get_llm

_log = logging.getLogger("nlsql.agent_core.nodes.intent_analyzer")

_COT_SYSTEM_PROMPT = (
    "You are analysing what a user is asking about a database. "
    "BEFORE reasoning about anything else, read the KB Business Rules and Feedback Rules in the user message — "
    "these are the first source of truth. Business rules define how domain terms map to actual data entities. "
    "Feedback rules are corrections from prior wrong answers that MUST be respected. "
    "Then think aloud in 3-5 natural sentences: What does the user want? "
    "Which business entities or metrics are involved (use business rule mappings if present)? What's the time scope? "
    "What's ambiguous or tricky? Write flowing prose — your reasoning is shown live to the user. "
    "Do NOT output JSON or bullet lists."
)


def _build_conversation_context(summary: str, recent: list[dict]) -> str:
    """Combine compacted summary + recent verbatim turns into a single context block."""
    parts = []
    if summary:
        parts.append(f"=== Session History (summarized) ===\n{summary}")
    if recent:
        lines = []
        for msg in recent:
            role = msg.get("role", "user")
            content = str(msg.get("content", ""))[:600]
            lines.append(f"{role}: {content}")
        parts.append("=== Recent Turns ===\n" + "\n".join(lines))
    return "\n\n".join(parts) if parts else "No prior conversation"


async def intent_analyzer_node(state: SQLAgentState) -> dict:
    """Analyse user intent — produce structured_intent + intent_classification."""
    # Early exit for non-SQL intents already classified by router
    if state.get("is_company_query") or state.get("is_conversational"):
        return {
            "structured_intent": {"metric": "", "dimensions": [], "filters": [],
                                   "time_range": "", "key_entities": [], 
                                   "complexity": "simple", "intent_summary": state["query"]},
            "intent_classification": {**DEFAULT_INTENT},
            "plan_chain_of_thought": "",
            "follow_up_type": "new",
        }

    query = state["query"]
    chat_history = state.get("chat_history", [])
    conversation_summary = state.get("conversation_summary", "")
    effective_tables = state.get("effective_tables", [])
    seeded_follow_up_type = state.get("follow_up_type") if state.get("follow_up_type") in ("new", "refine", "extend", "repeat") else None

    ranked_tables = rank_table_names_for_query(effective_tables, search_terms=query, limit=60)
    tables_preview = ", ".join(ranked_tables) + ("..." if len(effective_tables) > 60 else "")

    # Use session digest rendered block for unified context (falls back to old method if not available)
    session_digest_rendered = state.get("session_digest_rendered", "")
    if session_digest_rendered:
        conversation_context = session_digest_rendered
    else:
        conversation_context = _build_conversation_context(conversation_summary, chat_history)

    # Deterministic conversational/meta fallback. This keeps missed pre-router
    # cases out of the full NL→SQL reasoning path.
    fast_route = await classify_conversation_route(
        query,
        conversation_context=conversation_context,
        has_session_history=bool(chat_history or session_digest_rendered),
    )
    if fast_route.startswith("meta_"):
        await adispatch_custom_event("complexity_classified", {
            "is_complex": False,
            "reasoning": "Fast conversational route selected.",
        })
        return {
            "plan_chain_of_thought": "",
            "structured_intent": {
                "metric": "",
                "dimensions": [],
                "filters": [],
                "time_range": "",
                "key_entities": [],
                "complexity": "simple",
                "intent_summary": query,
            },
            "intent_classification": {
                **DEFAULT_INTENT,
                "is_meta_question": True,
            },
            "follow_up_type": "new",
            "response_mode": "meta",
            "meta_route": fast_route,
        }

    # Feedback rules from prior user corrections — available in state from the start.
    feedback_rules = state.get("feedback_rules", [])
    feedback_rules_ctx = ""
    if feedback_rules:
        rule_lines = [f"{i + 1}. {r}" for i, r in enumerate(feedback_rules)]
        feedback_rules_ctx = (
            "STRICT USER CORRECTIONS (from past feedback — ABSOLUTE OVERRIDE — you MUST follow these exactly, no exceptions):\n"
            "[Numbered newest-first. Rule #1 is the MOST RECENT and TAKES ABSOLUTE PRECEDENCE. If any rule conflicts with another, the lower-numbered rule wins.]\n"
            + "\n".join(rule_lines)
        )

    # Fetch KB business rules for authoritative domain terminology context.
    # These provide entity→table mappings (e.g. "opportunities = proposals") that
    # the LLM can use even in a fresh session without prior chat history.
    try:
        kb_rules = await KBAdapter().get_business_rules(query, state.get("company_code", ""), state["connection_id"])
    except Exception:
        kb_rules = []

    kb_rules_ctx = ""
    if kb_rules:
        rule_lines = [
            f"{i + 1}. {r['business_context']}" for i, r in enumerate(kb_rules[:8]) if r.get("business_context")
        ]
        if rule_lines:
            kb_rules_ctx = (
                "KB Business Rules (authoritative domain definitions — MANDATORY, you MUST apply these to every query):\n"
                "[Numbered newest-first. Rule #1 is the MOST RECENT and TAKES ABSOLUTE PRECEDENCE. If any rule conflicts with another, the lower-numbered rule wins.]\n"
                + "\n".join(rule_lines)
            )

    # Build the priority block — shown first so both CoT and structured output
    # treat these as the first source of truth before reading anything else.
    priority_parts = []
    if feedback_rules_ctx:
        priority_parts.append(feedback_rules_ctx)
    if kb_rules_ctx:
        priority_parts.append(kb_rules_ctx)

    priority_block = ""
    if priority_parts:
        priority_block = (
            "⚡ FIRST SOURCE OF TRUTH — You MUST read and strictly apply these before anything else:\n"
            "Rules are numbered newest-first. Rule #1 is ALWAYS the most recent and has ABSOLUTE PRECEDENCE over all others on the same topic. Do NOT follow a lower-priority (higher-numbered) rule if a higher-priority (lower-numbered) rule contradicts it.\n\n"
            + "\n\n".join(priority_parts)
            + "\n\n---\n\n"
        )

    user_message = f"""{priority_block}User Query: {query}

Available tables ({len(effective_tables)} total, most relevant shown):
{tables_preview}

Conversation context:
{conversation_context}

Analyse what the user is asking and produce the structured intent breakdown."""

    chain_of_thought: str = ""
    structured_intent: dict = {}
    intent_classification: dict = DEFAULT_INTENT.copy()

    # ── Phase 1: Stream chain-of-thought reasoning ────────────────────────
    if state.get("response_mode", "data") == "data":
        try:
            await adispatch_custom_event("intent_reasoning_start", {})
            cot_messages = [
                {"role": "system", "content": _COT_SYSTEM_PROMPT},
                {"role": "user", "content": user_message},
            ]
            async for chunk in get_llm().astream(cot_messages):
                content = getattr(chunk, "content", "") or ""
                if content:
                    chain_of_thought += content
                    await adispatch_custom_event("intent_reasoning_token", {"content": content})
                    await asyncio.sleep(0)
        except Exception as e:
            _log.warning(f"[intent_analyzer] CoT streaming failed: {e} — using fallback reasoning")
            chain_of_thought = (
                f"I'm analysing your question: \"{query}\". "
                "I'll identify the entities, metrics, and time scope so the planner "
                "and grounder can work with a clear target."
            )
            await adispatch_custom_event("intent_reasoning_token", {"content": chain_of_thought})

    # ── Phase 2: Structured intent ──────────────────────────────────────────
    analysis = None
    analysis_messages = [
        {"role": "system", "content": INTENT_ANALYSIS_PROMPT},
        {"role": "user", "content": user_message},
        {
            "role": "assistant",
            "content": f"My reasoning: {chain_of_thought}\n\nNow I'll output the structured analysis:",
        },
    ]

    session_goal: str = ""
    try:
        analyzer_llm = get_llm().with_structured_output(IntentAnalysis, method="function_calling")
        analysis: IntentAnalysis = await analyzer_llm.ainvoke(analysis_messages)

        structured_intent = (
            analysis.structured_intent.model_dump() if analysis.structured_intent else {}
        )
        intent_classification = analysis.intent_classification.model_dump()
        intent_classification.setdefault("needs_business_rules", True)
        session_goal = getattr(analysis, "session_goal", "") or ""
    except Exception as e:
        _log.error(f"[intent_analyzer] Structured intent call failed: {e} — using defaults")
        structured_intent = {
            "metric": "",
            "dimensions": [],
            "filters": [],
            "time_range": "",
            "key_entities": [],
            "complexity": "moderate",
            "intent_summary": query,
            "user_goal": "",
            "comparison_intent": "",
            "output_preference": "table",
        }

    is_complex = bool(intent_classification.get("needs_collaborative_planning", False))
    await adispatch_custom_event("complexity_classified", {
        "is_complex": is_complex,
        "reasoning": intent_classification.get("complexity_reasoning", ""),
    })

    # Extract follow_up_type from analysis (Phase 3 — smart-reuse shortcut)
    follow_up_type = seeded_follow_up_type or "new"
    try:
        if analysis and hasattr(analysis, "follow_up_type"):
            fut = analysis.follow_up_type
            if fut in ("new", "refine", "extend", "repeat"):
                if fut != "new" or not seeded_follow_up_type:
                    follow_up_type = fut
    except Exception:
        pass

    await adispatch_custom_event("intent_enriched", {
        "metric":            structured_intent.get("metric", ""),
        "intent_summary":    structured_intent.get("intent_summary", ""),
        "user_goal":         structured_intent.get("user_goal", ""),
        "comparison_intent": structured_intent.get("comparison_intent", ""),
        "output_preference": structured_intent.get("output_preference", ""),
        "session_goal":      session_goal,
        "follow_up_type":    follow_up_type,
        "complexity":        structured_intent.get("complexity", ""),
    })

    _log.info(
        "[INTENT] ─────────────────────────────────────────────────────────\n"
        "[INTENT]  metric           : %r\n"
        "[INTENT]  intent_summary   : %r\n"
        "[INTENT]  user_goal        : %r\n"
        "[INTENT]  comparison_intent: %r\n"
        "[INTENT]  output_preference: %r\n"
        "[INTENT]  session_goal     : %r\n"
        "[INTENT]  follow_up_type   : %r\n"
        "[INTENT]  complexity       : %r\n"
        "[INTENT]  collab_planning  : %r\n"
        "[INTENT] ─────────────────────────────────────────────────────────",
        structured_intent.get("metric", ""),
        structured_intent.get("intent_summary", ""),
        structured_intent.get("user_goal", ""),
        structured_intent.get("comparison_intent", ""),
        structured_intent.get("output_preference", ""),
        session_goal,
        follow_up_type,
        structured_intent.get("complexity", ""),
        is_complex,
    )

    return {
        "plan_chain_of_thought": chain_of_thought,
        "structured_intent": structured_intent,
        "intent_classification": intent_classification,
        "follow_up_type": follow_up_type,
        "session_goal": session_goal,
    }
