import operator
from typing import Annotated, Any, Optional, TypedDict
from pydantic import BaseModel, Field

from nlsql.agent_core.kb_types import (
    IntentClassification,
    IntentClassificationModel,
    KBBusinessRuleResult,
    KBColumnResult,
    KBKpiResult,
    KBTableResult,
    KBJoinResult,
    KBMandatoryFilterResult,
    KBMetricResult,
    KBConstraintResult,
    KBDerivedLogicResult,
    KBRoleMappingResult,
    KBUserFlowResult,
    PlanStep,
    StructuredIntent,
)
from nlsql.agent_core.schemas import SessionDigest, FollowUpType


# ---------------------------------------------------------------------------
# Merge reducer factories for accumulated KB results
# ---------------------------------------------------------------------------

def _merge_by(*keys: str):
    """Return a LangGraph reducer that merges lists by deduplicating on the given key fields.

    New items win on key collision. Items with all-empty key values are kept
    (they may be legitimate results without primary keys).
    """
    def reducer(existing: list, new: list) -> list:
        if not new:
            return existing
        key_fn = lambda item: tuple((item.get(k) or "") for k in keys)
        index: dict = {key_fn(item): i for i, item in enumerate(existing)}
        result = list(existing)
        for item in new:
            k = key_fn(item)
            if k in index:
                result[index[k]] = item  # new wins on conflict
            else:
                index[k] = len(result)
                result.append(item)
        return result
    return reducer


def _merge_unique_tables(existing: list, new: list) -> list:
    """Merge two table name lists with case-insensitive dedup (preserves original case)."""
    if not new:
        return existing
    seen = {t.lower() for t in existing}
    result = list(existing)
    for t in new:
        if t.lower() not in seen:
            seen.add(t.lower())
            result.append(t)
    return result


def _merge_ddl(existing: str, new: str) -> str:
    """Accumulate schema DDL strings — appends with separator, skips empty."""
    if not new:
        return existing
    if not existing:
        return new
    return existing + "\n\n" + new


def _merge_column_map(existing: dict, new: dict) -> dict:
    """Merge column maps — new table entries win on conflict."""
    if not new:
        return existing
    result = dict(existing)
    result.update(new)
    return result


def _trim_scratchpad(existing: list, new: list) -> list:
    """Append new entries and cap at 20 to prevent unbounded growth."""
    combined = existing + new
    return combined[-20:] if len(combined) > 20 else combined


# ---------------------------------------------------------------------------
# Main agent state
# ---------------------------------------------------------------------------

class SQLAgentState(TypedDict):
    # ── Immutable request context (set by router, never modified) ───────────
    query: str
    connection_id: int
    user_id: int
    user_name: str                       # current_user.name or username — used for personalised responses
    company_code: str
    db_type: str                        # "mysql" | "postgresql" | "mongodb"
    chat_history: list[dict]            # last 10 turns loaded from DB (or client-provided fallback)
    conversation_summary: str           # LLM-compacted summary of turns older than chat_history
    db_session_id: Optional[int]        # ChatSession.id — used for persistence in streaming.py

    # Time context
    user_time_context: str
    sql_dialect: str

    # Pre-loaded context (router, never modified)
    effective_tables: list[str]
    # For file-backed sources (excel/gsheet), carries the resolved locator
    # payload used by DuckDB execution.
    file_source: Optional[dict[str, Any]]
    sql_only: bool
    user_pinned_tables: list[str]  # tables explicitly chosen by user — always high-signal in grounder
    response_mode: str                    # "data" | "meta" | "chat_followup"
    response_style: str                   # "concise" | "normal" | "detailed"
    user_tone: str                        # "warm" | "direct" | "professional" | "curious"
    meta_route: str                       # "meta_explain" | "meta_sql" | "meta_chart" | ""
    # Resolved persona prompt hierarchy (INDUSTRY → COMPANY → USER). Empty string when none is set.
    # Built once in the router via resolve_persona_runtime and injected into assembled_context.
    prompt_context_block: str

    # ── Pre-fetched context for orchestrator and conversational agents ──────
    company_context: dict        # {name, description, technical_context} from CompanyConfig
    user_context: dict           # {role, team, preferences} from UserPreference
    kb_table_descriptions: Annotated[list[KBTableResult], _merge_by("table")]  # seed tables from KB

    # ── Dynamic plan (new) ──────────────────────────────────────────────────
    dynamic_plan: list                  # list[PlanStep] — set by dynamic_planner, mutated by reflector
    current_step_index: int             # which step dynamic_executor is on
    plan_chain_of_thought: str          # planner's reasoning text (for UI)
    orchestrator_exit: str               # "context_ready" | "direct_answer" — set by orchestrator/conversational agent
    reflection_count: int               # how many reflector iterations have run
    replan_count: int                   # how many UNABLE_TO_GENERATE replans have been triggered

    # ── Intent and clarification ────────────────────────────────────────────
    structured_intent: Optional[dict]
    intent_classification: Optional[IntentClassification]
    session_goal: str                                    # synthesised session-level goal (Phase 1: logged only)

    # ── Session memory (loaded once per request) ─────────────────────────────
    session_digest: Optional[SessionDigest]          # loaded once per request, read by all nodes
    follow_up_type: Optional[FollowUpType]           # set by intent_analyzer (Phase 3)
    session_digest_rendered: str                     # pre-rendered prompt block, built once after digest loads

    # ── Collaborative planning (COMPLEX path) ───────────────────────────────
    clarification_questions: list[dict]     # ClarificationQuestion model_dump() list from clarification_agent
    clarification_answers: list[dict]       # [{question_id, question_text, answer}] from interrupt resume
    pending_plan: list                      # PlanStep dicts from plan_generator; staged before approval
    business_plan_markdown: str             # human-readable plan shown to the user for approval
    plan_revision_count: int                # 0 = first draft; incremented on each Edit+Comment cycle
    plan_approved: bool                     # True after plan_approval_agent activates pending_plan → dynamic_plan
    plan_feedback: str                      # user's edit comment for the next revision pass
    plan_changes_summary: list[str]         # bullet list of changes vs prior plan (from plan_generator)

    # ── Scratchpad — append with cap at 20 ─────────────────────────────────
    scratchpad: Annotated[list[dict], _trim_scratchpad]

    # ── Feedback ────────────────────────────────────────────────────────────
    feedback_rules: list[str]
    # Approved feedback rules retrieved from per-company KB (doc_type='feedback_rule').
    # Rendered as the `=== APPROVED FEEDBACK RULES ===` section in the chat path.
    approved_feedback_rules: list[dict]
    # Instruction rules from feedback_instruction_{company_code} — injected as DOMAIN RULES.
    feedback_instructions: list[dict]
    # SQL examples from feedback_sql_example_{company_code} — injected as APPROVED SQL EXAMPLES.
    feedback_sql_examples: list[dict]

    # ── Feedback regeneration (set only when running feedback_regenerate graph) ─
    # When set, context_assembler prepends a FEEDBACK CONTEXT block before KB sections.
    feedback_context: Optional[dict]
    # Number of candidates the n-best generator should produce (default 3).
    n_best: int
    # Output of sql_n_best_generator. Each dict carries sql + strategy + rationale,
    # later enriched by batch_executor / batch_validator / sql_ranker with
    # exec_ok / validator_ok / scores / confidence.
    candidates: list[dict]

    # ── Schema (accumulating) ───────────────────────────────────────────────
    grounded_tables: Annotated[list[str], _merge_unique_tables]
    required_join_tables: list[str]
    schema_ddl: Annotated[str, _merge_ddl]
    column_map: Annotated[dict, _merge_column_map]

    # ── KB retrieval results (accumulating with dedup merge) ─────────────────
    kb_transformed_queries: dict                   # record_type -> transformed retrieval phrase; cached for request lifetime
    kb_tables:       Annotated[list[KBTableResult],        _merge_by("table")]
    kb_columns:      Annotated[list[KBColumnResult],       _merge_by("table", "column")]
    kb_joins:        Annotated[list[KBJoinResult],         _merge_by("left_table", "right_table", "left_column")]
    kb_metrics:      Annotated[list[KBMetricResult],       _merge_by("table", "column", "metric_name")]
    kb_constraints:     Annotated[list[KBConstraintResult],    _merge_by("table", "column", "bound")]
    kb_business_rules:  Annotated[list[KBBusinessRuleResult],  _merge_by("rule_id")]
    kb_derived_logic:   Annotated[list[KBDerivedLogicResult],  _merge_by("table", "output_column")]
    kb_role_mappings:  Annotated[list[KBRoleMappingResult], _merge_by("role_name")]
    kb_flows:          Annotated[list[KBUserFlowResult],    _merge_by("flow_name")]
    kb_kpis:           Annotated[list[KBKpiResult],         _merge_by("kpi_name")]
    mandatory_filters: Annotated[list[KBMandatoryFilterResult], _merge_by("primary_table", "sql_fragment")]

    # ── Conflict detection (context_assembler — idempotent across interrupt/resume) ─
    # Persisted so the LLM verdict is called exactly once and the user's choice
    # survives the graph checkpoint/resume cycle.
    conflict_verdict: Optional[dict]    # ConflictVerdict.model_dump() — None until first run
    conflict_resolution: Optional[str]  # user's interrupt choice: "1" | "2" | "3"

    # ── Assembled context for SQL generation ────────────────────────────────
    assembled_context: str
    # CTE blueprint written by sql_decomposer for complex queries; "" for simple ones.
    # Appended to assembled_context as a =SQL DECOMPOSITION PLAN= section before sql_generator.
    sql_technical_plan: str

    # Set by context_assembler when synthesis reports a metric/entity gap
    # (e.g. "METRIC NOT FOUND"). The reflector reads this to schedule a
    # targeted re-grounding step. Cleared after the gap is handled.
    context_gap_hint: str

    # ── Grounding / validation bookkeeping ──────────────────────────────────
    # Bumped each time table_grounder_node runs (initial + any re-grounding
    # dispatched by reflector). Caps how often we route back to the grounder
    # before forcing the executor-side kb_table_search path.
    grounding_attempts: int
    # Bumped every time the validator node completes a pass.
    validation_attempts: int
    # Populated by the validator with deterministic + LLM adherence findings,
    # available for UI / debugging. Reset on every new sql_generator attempt.
    plan_adherence_issues: list[str]

    # ── SQL generation loop ─────────────────────────────────────────────────
    generated_sql: str
    eval_errors: list[str]
    retry_count: int
    # Separate budget for execution-error retries (collation mismatch, missing
    # column at execution time, type errors, …). Independent from retry_count
    # so a query that consumed adherence retries can still get one execution
    # repair attempt.
    execution_retry_count: int
    orchestrator_messages: Annotated[list[dict], operator.add]   # ReAct trace — tool calls + observations
    # True once the validator has executed the SQL successfully OR exhausted
    # its execution-retry budget. response_synthesizer reads this and skips
    # re-execution when set.
    sql_executed: bool
    blocked_reason: str

    # ── Learning intent (set by learning_classifier_node) ────────────────────
    is_learning: bool          # True when the message is a teaching/instruction, not a query
    is_conversational: bool    # True when the message is out-of-scope/conversational, not a DB query
    is_company_query: bool     # True when the user asks about their organization itself (e.g., "What is Maven?")
    extracted_rule: str        # normalized rule text; empty for queries and conversational
    learning_type: str         # "table_mapping" | "term_definition" | "sort_rule" | "source_correction" | "filter_rule" | "none"

    # ── Final output ────────────────────────────────────────────────────────
    query_result: Optional[list[dict]]
    final_response: str
    error_message: Optional[str]
