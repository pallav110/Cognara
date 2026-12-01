import os

from langgraph.graph import StateGraph, START, END
from langgraph.checkpoint.memory import MemorySaver

from config.settings import UNIVERSAL_CLARIFICATION_ENABLED, NLSQL_FOLLOWUP_SHORTCUT_ENABLED
from nlsql.agent_core.state import SQLAgentState
from nlsql.agent_core.nodes.intent_analyzer import intent_analyzer_node
from nlsql.agent_core.nodes.sql_modifier import sql_modifier_node
from nlsql.agent_core.nodes.meta_responder import meta_responder_node
from nlsql.agent_core.nodes.orchestrator_agent import orchestrator_agent_node
from nlsql.agent_core.nodes.conversational_agent import conversational_agent_node
from nlsql.agent_core.nodes.context_assembler import context_assembler_node
from nlsql.agent_core.nodes.sql_generator import sql_generator_node
from nlsql.agent_core.nodes.validator import validator_node
from nlsql.agent_core.nodes.response_synthesizer import response_synthesizer_node
from nlsql.agent_core.nodes.clarification_agent import clarification_agent_node
from nlsql.agent_core.nodes.plan_generator import plan_generator_node
from nlsql.agent_core.nodes.plan_approval_agent import plan_approval_agent_node
from nlsql.agent_core.nodes.sql_decomposer import sql_decomposer_node
from nlsql.agent_core.nodes.sql_n_best_generator import sql_n_best_generator_node
from nlsql.agent_core.nodes.batch_executor import batch_executor_node
from nlsql.agent_core.nodes.batch_reflector import batch_reflector_node
from nlsql.agent_core.nodes.batch_validator import batch_validator_node
from nlsql.agent_core.nodes.sql_ranker import sql_ranker_node

# Feature flag for orchestrator-based architecture
ORCHESTRATOR_AGENT_ENABLED = os.getenv("ORCHESTRATOR_AGENT_ENABLED", "true").lower() == "true"


def _is_reusable_followup_turn(turn) -> bool:
    """A clarified data turn is still a valid base for reuse."""
    return bool(
        turn
        and getattr(turn, "outcome", None) in ("success", "clarified")
        and getattr(turn, "generated_sql", "")
    )


def _route_after_intent(state: SQLAgentState) -> str:
    """Route after intent analysis — meta, shortcut, conversational, clarification, or orchestrator.

    Priority order:
      1. sql_only → orchestrator_agent (no UI for clarification)
      2. Meta-question fast-path: user asks ABOUT a prior turn → meta_responder → END
      3. Conversational agent branch: company info, informational queries
      4. Follow-up shortcut (Phase 3, behind feature flag): refine/extend of a
         successful prior turn → sql_modifier → validator.
      5. Clarification gate (conditional): only ambiguous or complex queries.

    Rollback escape hatch: when ``UNIVERSAL_CLARIFICATION_ENABLED`` is False,
    fall back to the pre-rewire split — only ``needs_collaborative_planning``
    queries enter clarification, everything else goes straight to orchestrator_agent.
    """
    if state.get("sql_only", False):
        return "orchestrator_agent"

    # Meta-question fast-path — user asking about a prior turn.
    # Always route to meta_responder when detected; it handles the "no history"
    # case gracefully. Falling through to the full pipeline would interpret the
    # meta-question as a data query (wrong behavior).
    ic = state.get("intent_classification") or {}
    if ic.get("is_meta_question", False):
        return "meta_responder"

    # Conversational agent branch — company info, informational, in-graph chat
    if state.get("is_company_query") or state.get("is_conversational"):
        return "conversational_agent"

    # Phase 3 follow-up shortcut — behind feature flag
    if NLSQL_FOLLOWUP_SHORTCUT_ENABLED:
        follow_up_type = state.get("follow_up_type")
        if follow_up_type in ("refine", "extend", "repeat"):
            session_digest = state.get("session_digest")
            if session_digest and session_digest.recent_turns:
                for turn in session_digest.recent_turns:
                    if _is_reusable_followup_turn(turn):
                        return "sql_modifier"

    if not UNIVERSAL_CLARIFICATION_ENABLED:
        if ic.get("needs_collaborative_planning", False):
            return "clarification_agent"
        return "orchestrator_agent"

    # ── Clarification Gate: only when genuinely needed ──────────────────────
    # Simple, well-specified queries bypass clarification entirely.
    # Only route to clarification when:
    #   A. intent_analyzer flagged needs_clarification (ambiguous query)
    #   B. Structural complexity = "complex" (4+ tables per LLM judgment)
    #   C. Join-heavy AND 4+ key entities (corroborated multi-table)
    si = state.get("structured_intent") or {}

    # A: Ambiguity signal from intent_analyzer
    if ic.get("needs_clarification", False):
        return "clarification_agent"

    # B: LLM-judged structural complexity
    if str(si.get("complexity", "")).lower() == "complex":
        return "clarification_agent"

    # C: Corroborated multi-table investigation (threshold aligned with "complex = 4+ tables")
    if ic.get("is_join_heavy") and len(si.get("key_entities") or []) >= 4:
        return "clarification_agent"

    # Simple queries skip clarification entirely
    return "orchestrator_agent"


def _route_after_clarification(state: SQLAgentState) -> str:
    """After clarification, choose SIMPLE (orchestrator_agent) or COMPLEX (plan_generator).

    Decoupled from the 'should we ask the user?' decision (which clarification
    has already made). This routing is purely about SYSTEM complexity — does
    this query need plan_generator's collaborative multi-step investigation,
    or can the SIMPLE orchestrator pipeline handle it directly?

    DELIBERATELY DOES NOT consult `intent_classification.needs_collaborative_planning`.
    That flag is set by intent_analyzer for AMBIGUITY (which the universal
    clarification gate now handles on its own — see CLARIFICATION_AGENT_PROMPT).
    Reusing it here would re-route simple-but-ambiguous queries (e.g. "show me
    sales" with no time period) into plan_approval after their clarification
    answer comes back, which is exactly the bug clarification was meant to
    avoid. Routing must be based on STRUCTURAL complexity signals only.

    Routing rules (any of these → plan_generator):
      A. structured_intent.complexity == "complex" (LLM judged 4+ tables / nested logic)
      B. is_join_heavy AND 4+ key entities (corroborated multi-table investigation)
    Otherwise → orchestrator_agent (SIMPLE pipeline).
    """
    if state.get("sql_only", False):
        return "orchestrator_agent"

    ic = state.get("intent_classification") or {}
    si = state.get("structured_intent") or {}

    # A: LLM-judged structural complexity.
    if str(si.get("complexity", "")).lower() == "complex":
        return "plan_generator"

    # B: corroborated multi-table investigation. Threshold raised from 3 → 4
    # entities so it aligns with the prompt's own "complex = 4+ tables"
    # definition and doesn't fire for every moderately-joined query.
    if ic.get("is_join_heavy") and len(si.get("key_entities") or []) >= 4:
        return "plan_generator"

    return "orchestrator_agent"


def _route_after_orchestrator(state: SQLAgentState) -> str:
    """Route after orchestrator: always to context_assembler."""
    return "context_assembler"


def _route_after_plan_approval(state: SQLAgentState) -> str:
    """Route to orchestrator_agent on approval; plan_generator handles edit via Command."""
    if state.get("plan_approved", False):
        return "orchestrator_agent"
    return "plan_generator"


def _build_orchestrator_graph():
    """Build and compile the NL→SQL agent graph with orchestrator-based architecture.

    Replaces planner→table_grounder→dynamic_executor→reflector with a single
    ReAct orchestrator that dynamically decides which KB tools to invoke.

    SIMPLE path:
        intent_analyzer → conversational_agent → response_synthesizer → END (company/info queries)
        intent_analyzer → clarification_agent [interrupt iff questions > 0]
          → orchestrator_agent → context_assembler → sql_generator → validator
          → response_synthesizer → END

    COMPLEX path (complexity=complex, join-heavy 4+, or LLM-flagged):
        intent_analyzer → clarification_agent [interrupt #1, skipped if 0 questions]
          → plan_generator → plan_approval_agent [interrupt #2]
          ├─ approve → orchestrator_agent → context_assembler → sql_generator → validator → response_synthesizer → END
          └─ edit+comment → plan_generator ⟲ (max 3 revisions then auto-approve)
    """
    builder = StateGraph(SQLAgentState)

    # Core nodes
    builder.add_node("intent_analyzer", intent_analyzer_node)
    builder.add_node("orchestrator_agent", orchestrator_agent_node)
    builder.add_node("conversational_agent", conversational_agent_node)
    builder.add_node("context_assembler", context_assembler_node)
    builder.add_node("sql_generator", sql_generator_node)
    builder.add_node("validator", validator_node)
    builder.add_node("response_synthesizer", response_synthesizer_node)

    # COMPLEX path nodes
    builder.add_node("clarification_agent", clarification_agent_node)
    builder.add_node("plan_generator", plan_generator_node)
    builder.add_node("plan_approval_agent", plan_approval_agent_node)

    # SQL decomposer: skeleton-first CTE blueprint (between context_assembler and sql_generator)
    builder.add_node("sql_decomposer", sql_decomposer_node)
    builder.add_edge("sql_decomposer", "sql_generator")

    # ── Feedback regeneration sub-graph ─────────────────────────────────────
    builder.add_node("sql_n_best_generator", sql_n_best_generator_node)
    builder.add_node("batch_executor", batch_executor_node)
    builder.add_node("batch_reflector", batch_reflector_node)
    builder.add_node("batch_validator", batch_validator_node)
    builder.add_node("sql_ranker", sql_ranker_node)
    builder.add_edge("sql_n_best_generator", "batch_executor")
    builder.add_edge("batch_executor", "batch_reflector")
    builder.add_edge("batch_reflector", "batch_validator")
    builder.add_edge("batch_validator", "sql_ranker")
    builder.add_edge("sql_ranker", END)

    builder.add_edge(START, "intent_analyzer")

    # Follow-up shortcut node (Phase 3)
    builder.add_node("sql_modifier", sql_modifier_node)
    builder.add_edge("sql_modifier", "validator")

    # Meta-responder node (conversational explainability)
    builder.add_node("meta_responder", meta_responder_node)
    builder.add_edge("meta_responder", END)

    # Route after intent: orchestrator, conversational, clarification, meta, or sql_modifier
    builder.add_conditional_edges(
        "intent_analyzer",
        _route_after_intent,
        {
            "orchestrator_agent": "orchestrator_agent",
            "conversational_agent": "conversational_agent",
            "clarification_agent": "clarification_agent",
            "sql_modifier": "sql_modifier",
            "meta_responder": "meta_responder",
        },
    )

    # Conversational agent → END (direct answer path - bypass response_synthesizer)
    builder.add_edge("conversational_agent", END)

    # Universal gate: clarification routes to SIMPLE (orchestrator_agent) or COMPLEX (plan_generator)
    builder.add_conditional_edges(
        "clarification_agent",
        _route_after_clarification,
        {"orchestrator_agent": "orchestrator_agent", "plan_generator": "plan_generator"},
    )
    builder.add_edge("plan_generator", "plan_approval_agent")

    # plan_approval_agent: approve → orchestrator_agent; edit → plan_generator (via Command in node)
    builder.add_conditional_edges(
        "plan_approval_agent",
        _route_after_plan_approval,
        {"orchestrator_agent": "orchestrator_agent", "plan_generator": "plan_generator"},
    )

    builder.add_conditional_edges(
        "orchestrator_agent",
        _route_after_orchestrator,
        {"context_assembler": "context_assembler"},
    )

    # context_assembler routes via Command to: sql_generator | orchestrator_agent (on metric gap)
    builder.add_edge("sql_generator", "validator")
    # validator routes via Command to: sql_generator | orchestrator_agent | response_synthesizer
    builder.add_edge("response_synthesizer", END)

    return builder.compile(checkpointer=MemorySaver())


def _build_legacy_graph():
    """Build legacy graph with planner→table_grounder→dynamic_executor→reflector pipeline.
    
    Used when ORCHESTRATOR_AGENT_ENABLED=false for rollback capability.
    """
    # Import legacy nodes only when needed
    from nlsql.agent_core.nodes.planner import planner_node
    from nlsql.agent_core.nodes.table_grounder import table_grounder_node
    from nlsql.agent_core.nodes.dynamic_executor import dynamic_executor_node
    from nlsql.agent_core.nodes.reflector import reflector_node

    builder = StateGraph(SQLAgentState)

    # Core nodes
    builder.add_node("intent_analyzer", intent_analyzer_node)
    builder.add_node("planner", planner_node)
    builder.add_node("table_grounder", table_grounder_node)
    builder.add_node("dynamic_executor", dynamic_executor_node)
    builder.add_node("reflector", reflector_node)
    builder.add_node("context_assembler", context_assembler_node)
    builder.add_node("sql_generator", sql_generator_node)
    builder.add_node("validator", validator_node)
    builder.add_node("response_synthesizer", response_synthesizer_node)

    # COMPLEX path nodes
    builder.add_node("clarification_agent", clarification_agent_node)
    builder.add_node("plan_generator", plan_generator_node)
    builder.add_node("plan_approval_agent", plan_approval_agent_node)

    builder.add_node("sql_decomposer", sql_decomposer_node)
    builder.add_edge("sql_decomposer", "sql_generator")

    builder.add_node("sql_n_best_generator", sql_n_best_generator_node)
    builder.add_node("batch_executor", batch_executor_node)
    builder.add_node("batch_reflector", batch_reflector_node)
    builder.add_node("batch_validator", batch_validator_node)
    builder.add_node("sql_ranker", sql_ranker_node)
    builder.add_edge("sql_n_best_generator", "batch_executor")
    builder.add_edge("batch_executor", "batch_reflector")
    builder.add_edge("batch_reflector", "batch_validator")
    builder.add_edge("batch_validator", "sql_ranker")
    builder.add_edge("sql_ranker", END)

    builder.add_edge(START, "intent_analyzer")

    builder.add_node("sql_modifier", sql_modifier_node)
    builder.add_edge("sql_modifier", "validator")

    builder.add_node("meta_responder", meta_responder_node)
    builder.add_edge("meta_responder", END)

    # Legacy routing (kept for compatibility)
    def _route_after_planner_legacy(state: SQLAgentState) -> str:
        return "table_grounder"

    def _route_after_executor_legacy(state: SQLAgentState) -> str:
        plan = state.get("dynamic_plan", [])
        idx = state.get("current_step_index", 0)
        if idx < len(plan):
            return "dynamic_executor"
        if state.get("plan_approved", False):
            return "context_assembler"
        return "reflector"

    # Route after intent (legacy paths)
    def _route_after_intent_legacy(state: SQLAgentState) -> str:
        if state.get("sql_only", False):
            return "planner"
        ic = state.get("intent_classification") or {}
        if ic.get("is_meta_question", False):
            return "meta_responder"
        if not UNIVERSAL_CLARIFICATION_ENABLED:
            if ic.get("needs_collaborative_planning", False):
                return "clarification_agent"
            return "planner"
        si = state.get("structured_intent") or {}
        if ic.get("needs_clarification", False):
            return "clarification_agent"
        if str(si.get("complexity", "")).lower() == "complex":
            return "clarification_agent"
        if ic.get("is_join_heavy") and len(si.get("key_entities") or []) >= 4:
            return "clarification_agent"
        return "planner"

    # Route after clarification (legacy paths)
    def _route_after_clarification_legacy(state: SQLAgentState) -> str:
        if state.get("sql_only", False):
            return "planner"
        ic = state.get("intent_classification") or {}
        si = state.get("structured_intent") or {}
        if str(si.get("complexity", "")).lower() == "complex":
            return "plan_generator"
        if ic.get("is_join_heavy") and len(si.get("key_entities") or []) >= 4:
            return "plan_generator"
        return "planner"

    def _route_after_plan_approval_legacy(state: SQLAgentState) -> str:
        if state.get("plan_approved", False):
            return "dynamic_executor"
        return "plan_generator"

    builder.add_conditional_edges(
        "intent_analyzer",
        _route_after_intent_legacy,
        {
            "planner": "planner",
            "clarification_agent": "clarification_agent",
            "sql_modifier": "sql_modifier",
            "meta_responder": "meta_responder",
        },
    )

    builder.add_conditional_edges(
        "planner",
        _route_after_planner_legacy,
        {"table_grounder": "table_grounder"},
    )

    builder.add_conditional_edges(
        "clarification_agent",
        _route_after_clarification_legacy,
        {"planner": "planner", "plan_generator": "plan_generator"},
    )
    builder.add_edge("plan_generator", "plan_approval_agent")

    builder.add_conditional_edges(
        "plan_approval_agent",
        _route_after_plan_approval_legacy,
        {"dynamic_executor": "dynamic_executor", "plan_generator": "plan_generator"},
    )

    builder.add_conditional_edges(
        "dynamic_executor",
        _route_after_executor_legacy,
        {
            "dynamic_executor": "dynamic_executor",
            "reflector": "reflector",
            "context_assembler": "context_assembler",
        },
    )

    builder.add_edge("sql_generator", "validator")
    builder.add_edge("response_synthesizer", END)

    return builder.compile(checkpointer=MemorySaver())


def build_graph():
    """Build and compile the NL→SQL agent graph.
    
    Uses ORCHESTRATOR_AGENT_ENABLED feature flag to select between:
    - New orchestrator-based architecture (_build_orchestrator_graph)
    - Legacy planner→grounder→executor→reflector pipeline (_build_legacy_graph)
    """
    if ORCHESTRATOR_AGENT_ENABLED:
        return _build_orchestrator_graph()
    return _build_legacy_graph()


# Build once at module load time — avoids first-request latency spike
_graph = build_graph()


def get_graph():
    return _graph
