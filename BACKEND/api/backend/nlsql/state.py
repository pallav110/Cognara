from typing import Any, Optional
from typing_extensions import TypedDict
from pydantic import BaseModel, Field


class TimezoneExtraction(BaseModel):
    is_timezone_query: bool = Field(
        description="True if the user is asking about the current time or date in a specific location. "
                    "Consider conversation context for follow-ups like 'in London?' or 'and Tokyo?'."
    )
    iana_timezone: str = Field(
        description="IANA timezone name e.g. 'Asia/Seoul', 'Europe/London'. NEVER return a UTC offset. "
                    "Empty if is_timezone_query is False."
    )
    location_name: str = Field(
        description="Display-friendly location name e.g. 'Seoul', 'London'. "
                    "Empty if is_timezone_query is False."
    )


class NLSQLState(TypedDict, total=False):
    # ── Core inputs ──────────────────────────────────────────────────────────
    query: str
    connection_id: str
    group_id: Optional[int]
    group_schema_card: Optional[dict]
    group_member_connection_ids: list
    grounded_connection_ids: list
    grounded_table_bindings: list  # [{table, connection_id, engine?}, ...]
    group_execution_mode: Optional[str]  # "single" | "multi_hop"
    hop_plan: list
    hop_results: list
    merged_result: Any
    partial_result: bool  # True when a group member failed and only the surviving side is shown
    partial_sources: list  # [{connection_id, error}, ...] members that did not contribute
    group_join_blocked: Optional[dict]  # soft fail when 2+ conns but no join path
    connection_error: Optional[str]  # set by router when connection_id is missing/invalid/inaccessible;
                                     # None means a usable connection is registered. mini_explainer_node
                                     # surfaces a friendly message instead of routing to supervisor when
                                     # a data query arrives with this set.
    company_code: str
    user_id: str
    user_name: str
    user_localtime: str
    user_tz: str
    db_session_id: int
    chat_history: list
    sql_only: bool                 # admin playground: skip execution (preview mode)
    run_sql: Optional[str]         # admin playground: user-supplied SQL to execute (run mode)
    bypass_interrupts: bool        # skip interactive interrupts (e.g. background/dashboard runs)
    is_dashboard_assist: bool      # True when run by the Dashboard Chat Assistant
    is_dashboard_modification: bool # True → route directly to sql_modifier (bypass phase1/mini_explainer)
    is_dashboard_creation: bool    # True → skip KB early_sql, generate fresh SELECT query
    is_report_modification: bool   # True → route directly to sql_modifier (bypass phase1)
    # NOTE: db (AsyncSession) is NOT stored in state — not msgpack-serializable.
    # Pass via config["configurable"]["db"] instead.

    # ── Navigation context (FE viewing + recent opens; intent + early prompts) ─
    viewing_context: Optional[dict]   # current focus {type,id,name,...}
    recent_views: list                # up to 4 recent {type,id,name}
    nav_context_block: str            # formatted text for classifier / agent

    # ── Pre-graph ────────────────────────────────────────────────────────────
    response_style: str          # "concise" | "normal" | "detailed"
    user_tone: str               # "warm" | "direct" | "professional" | "curious"
    greeting_context: str        # "first_visit" | "returning" | "frustrated" | "neutral"

    # ── Classification ───────────────────────────────────────────────────────
    intent_classification: dict  # {intent, is_data_query, is_meta, follow_up_type, meta_route, complexity}
    follow_up_type: str          # "new" | "repeat" | "refine" | "extend"
    meta_route: str

    # ── Phase 1: Query Breakdown ─────────────────────────────────────────────
    session_goal: str            # synthesised session-level goal (Phase 1: logged only)
    intent_needs_refresh: bool   # mini_explainer clarified → re-run phase1 before supervisor
    intent_refresh_complete: bool # phase1 refresh pass done → route to supervisor
    mini_explainer_pending_clarification: dict # {question} — set when ambiguity detected, cleared after interrupt
    mini_explainer_pending_intent_clarification: dict # {base, query, ...} — set when intent clarification needed, cleared after interrupt
    pending_open_question: Optional[dict] # {question: str, raw: str} — set by explainer_node when it asked an open question; None otherwise
    structured_intent: dict      # {metric, dimensions, filters, time_range, key_entities,
                                 #  complexity, is_ambiguous, clarification}
    grounded_tables: list        # list[str] — projection of schema_commitments (canonical live
                                 # names). Still written directly by grounding_node today;
                                 # once wired, schema_commitments is the source of truth and
                                 # this list is derived from it. Do not treat ranked retrieval
                                 # or join-bridge extras as membership.
    available_tables: list       # list[str] — full usable table list from langchain_db (cached)
    effective_tables: list       # list[str] — RBAC-resolved table scope (router / fallback_prepare)
    sql_dialect: str             # dialect string for SQL generation (router / snapshot_pin)

    # ── Feedback node (runs before grounding) ────────────────────────────────
    hints: dict                  # {table_hints, exclude_tables, column_hints, filter_hints}
                                 # table_hints: hard-add these to grounded set
                                 # exclude_tables: remove from semantic results
                                 # column_hints: columns that must appear in retrieved context
                                 # filter_hints: SQL filter conditions to inject into context
    early_sql: str               # set when approved/adjusted SQL found → skip grounding→phase5, go to validator
    feedback_decision: str       # "exact_match"|"filter_change"|"hints_only"|"no_match" (observability)
    feedback_examples: list      # [{question, sql}] — top-k approved SQL samples; grounding soft-seeds tables from these
    feedback_rules: list         # list[str] — distilled correction rules + admin instructions from feedback collections
                                 # planner uses these to steer tool selection, retrieval, and plan synthesis
    feedback_connection_summary: str  # connection-level rollup of all live approved rules (long-tail beyond top-k)

    # ── Grounding node outputs ────────────────────────────────────────────────
    join_conditions: list        # [{from_table, from_col, to_table, to_col}] from NetworkX
    column_context: dict         # {table_name: [col_name, ...]} from metadata-filtered Qdrant
    grounding_conflict: dict     # {entity, hint_table, semantic_table} — triggers interrupt
    grounding_failure: dict      # {code, message, retryable, details} — precise abstain reason
    commitment_choice: dict      # {slot_id, options: [{option_id, table, column, bind}]}
    resolved_commitments: dict     # {slot_id: {option_id, table, column, bind}} durable bindings
    last_commitment_clarification_signature: tuple  # (slot_id, sorted option_ids) for repeat detection
    grounding_resolution: dict     # {required_tables, failure_code, selected_relationship_ids?}
    catalog_source: str          # live | live+published_snapshot | published_snapshot | unavailable
    catalog_fallback_run_id: str # governed run used for same-connection snapshot fallback
    stale_hint: dict             # {hint_table, candidates} — triggers interrupt
    grounding_dual_candidates: dict  # {option_a, option_b, shared_tables, scores} — 2-way
                                 # likelihood tie; dual_interrupt runs both SQL paths then asks.
    dual_path_results: dict      # {option_a, option_b, shared_tables, scores, paths:{...}}
                                 # filled after both arms run; cleared after user picks.
    dual_path_resolved: bool     # True when user picked a dual SQL card — outer graph skips re-exec.
    transformed_queries: dict    # {table, column, metric, ...} stored by grounding for planner reuse
    glossary_hits: list          # [{term, definition, mentioned_table_hint, mentioned_column_hints,
                                 #  schema_linked, related_table, related_columns}] from onboard_company
                                 # glossary (set by grounding_node); definitions threaded into
                                 # assembled_context so intent stays grounded without a table link
    resolved_values: list        # [{table, column, question_value, db_value, score}] — filter literal
                                 # corrections from kb_values entity/value grounding (set by grounding_node);
                                 # phase3_assembler injects these as authoritative literal substitutions,
                                 # same as mandatory_filters, so phase5_sql_gen uses the real stored value
    ambiguous_values: list       # [{table, column, question_value, candidates: [{value, score}, ...]}] —
                                 # value-grounding matches with two close, distinct candidates (set by
                                 # grounding_node); never auto-corrected. phase5_sql_gen asks for
                                 # clarification instead of guessing when this is non-empty.
    dropped_value_filters: list  # [{filter_hint, reason}] — filter_hints that never reached a
                                 # kb_values lookup (unresolvable column name, not an equality/IN
                                 # filter, etc). Diagnostic only — set by grounding_node so "why didn't
                                 # value grounding fire" is visible directly in the node's output.
    ranked_grounded_tables: list # list[str] — grounded_tables ordered by RRF score descending
                                 # (hard hints first, then semantic candidates by score); use this
                                 # for Recall@K, MRR, nDCG evaluation — not the unordered grounded_tables
    rrf_score_breakdown: list    # list[dict] — per-table RRF trace for eval/LangSmith:
                                 # {rank, table, in_final_grounded, rrf_score, arms_hit, n_arms,
                                 #  qdrant_table_phrase, qdrant_col_phrase, qdrant_col_hints,
                                 #  is_hard_hint, is_top2_phrase, is_schema_exact}
    grounding_steps: dict        # observability snapshot written by grounding_node
                                 # {before_hints, after_hints, fuzzy_match_log, table_provenance, ...}
    schema_explorer_trace: dict  # bounded fallback trace; no credentials, samples, or raw reasoning

    # ── Schema commitment (dict/list payloads; unused until grounding cutover) ─
    requirement_slots: list      # dumped RequirementSlot objects
    plan_constraints: dict       # {output_preference, comparison_intent, query_shape,
                                 #  complexity, user_goal} — not coverage slots
    grounding_candidates: list   # dumped SchemaCandidate objects; not a join set
    cruft_excluded_tables: list  # Phase 5 framework/internal tables dropped during grounding
    semantic_layer_consumption: dict  # phase 1–5 consumption counters from phase3_assembler
    schema_commitments: list     # dumped SchemaCommitment objects; authoritative table set
    promotion_trace: list        # dumped PromotionEvent objects; append-only
    schema_catalog: dict         # dumped QuerySchemaCatalog
    join_proofs: dict            # dumped JoinProofSet
    commitment_status: str       # "success" | "clarify" | "abstain" | "unproved_join"
    metric_binding_conflicts: list  # approved metric definitions with conflicting table/column bindings
    runtime_metric_binding: dict # turn-scoped metric binding explicitly selected by the user
    runtime_dimension_bindings: list # turn-scoped dimension bindings explicitly selected by the user
    dual_feedback_proposal: dict # proposed-only learning artifact; never auto-promoted

    # ── Planner node outputs ──────────────────────────────────────────────────
    plan_approved: bool          # True when user confirmed (complex/medium) or auto-proceeded (simple)
    planner_context: dict        # rich technical JSON: {grounded_tables, join_conditions,
                                 #  column_context, selected_tools, retrieval_queries,
                                 #  kb_results, filter_hints, investigation_plan}
    planner_clarification_count: int   # number of user correction loops so far (max 3)
    planner_clarification_notes: list  # list[str] — user corrections accumulated across loops
    planner_pending_clarification: dict    # {questions, signatures, markdown, context} — stored before interrupt
    planner_pending_preview: dict          # {markdown, investigation_plan, execution_checklist, planner_context, fingerprint}
    planner_asked_questions: list          # [{signature, question, answer}] — dedup audit trail
    planner_reviewed_plan_fingerprint: str # sha256[:16] of last plan user reviewed; prevents duplicate previews

    # ── Phase 1.5: Planner (lead agent of Phase 2) ───────────────────────────
    investigation_plan: dict     # {subcomponents: [...], join_strategy, retrieval_targets,
                                 #  aggregation, is_multi_step}
    execution_checklist: list    # [{step, objective, required_context, sql_hint}]
                                 # validator-side checklist derived from subcomponents;
                                 # phase4 checks each step is covered in assembled_context

    # ── Phase 3: Graph-based join planning (networkx) ────────────────────────
    intermediate_tables: list    # list[str] — bridge tables added by join planner
    join_planning_failed: bool   # True when no nx path found → phase4 conflict

    # ── Phase 2: Parallel Subagents ──────────────────────────────────────────
    schema_agent_result: dict    # {table_name: {ddl, columns, derived_logic}}
    kb_agent_result: dict        # {joins, metrics, constraints, business_rules, mandatory_filters, kpis}
    feedback_agent_result: list  # [{rule_text, is_valid}]
    merge_conflicts: list        # list[str]

    # ── Phase 3: Context Assembler ───────────────────────────────────────────
    assembled_context: Any  # dict (JSON with priorities) or str fallback

    # ── Phase 4: Context Validator ───────────────────────────────────────────
    context_gaps: list           # list[str]
    context_conflicts: list      # list[str]
    context_decision: str        # "proceed" | "replan" | "replan_planner" | "replan_grounding" | "interrupt" | "phase4_clarification_pending"
    gap_fill_instructions: str
    replan_count: int
    phase4_pending_clarification: dict  # {question, context} — set when LLM decides replan_planner, cleared after interrupt
    clarification_pairs: list     # [{"question": str, "answer": str}] captured across clarification flows

    # ── Phase 5: SQL Generation ──────────────────────────────────────────────
    generated_sql: str
    sql_explanation: str
    sql_retry_count: int
    sql_leak_retried: bool        # True after one grow+regenerate for SQL_LEAKED_TABLE

    # ── Post-graph Validator ─────────────────────────────────────────────────
    validation_passed: bool
    validation_errors: list      # list[str]
    join_guardrail_blocked: bool

    # ── Reflector (post-execution result reflection) ─────────────────────────
    reflection_count: int
    reflection_feedback: list    # list[str] — gaps found in executed result
    reflection_decision: str     # "proceed" | "retry"

    # ── Executer ─────────────────────────────────────────────────────────────
    query_result: list           # list[dict]
    execution_error: Optional[str]
    raw_execution_error: Optional[str]
    rows_count: int

    # ── Response ─────────────────────────────────────────────────────────────
    response_type: str           # "chart" | "table" | "answer" | "scalar"
    chart_spec: Optional[dict]
    final_response: str
    claim_verification: dict
    response_mode: str           # "data" | "meta" | "conversational"
    answer_authority: str        # "approved" | "provisional_schema"; presentation only, never SQL authority
    follow_ups: list             # [{label, query, kind}] nearby next questions
    force_answer: bool           # user asked to try anything / nearest answer
    recovery_attempt: int        # 0–3 nearby retries after an empty result
    recovery_note: str           # plain-English note when a nearby window was used
    recovery_tried: list         # window keys already tried
    recovery_base_query: str     # original question for recovery rewrites

    # ── SQL Modifier path ────────────────────────────────────────────────────
    prior_sql: str
    modification_type: str       # "cosmetic" | "structural"
    dashboard_widgets_context: list  # [{widget_id, title, sql_query}, ...]
    prior_widget_id: Optional[int]   # widget ID resolved by sql_modifier

    # ── Learning / company / platform intent handling (meta_agent branches) ──
    extracted_rule: str
    learning_type: str

    # ── Feedback Regeneration path ───────────────────────────────────────────
    candidates: list[dict]
    n_best: int
    feedback_context: dict
    approved_feedback_rules: list
    feedback_instructions: list
    feedback_sql_examples: list
    db_type: str
    retry_count: int
    mandatory_filters: list

    # ── Simple-NL-SQL fallback / explorer pipeline ───────────────────────────
    explorer_question: str       # enriched question for explorer (clarifications merged)
    snapshot_id: str
    catalog_source: str          # metakb | live_fallback | unavailable
    metakb_catalog_id: int
    metakb_generation: int
    metakb_snapshot_fingerprint: str
    metakb_scope_fingerprint: str
    metakb_omissions: list[dict]
    schema_explorer_result: dict
    explorer_outcome: str
    join_execution_policy: str
    sql_pack: str
    schema_explorer_blocked: bool
    schema_explorer_blocked_message: str
    explorer_rerun: bool
    explorer_required_reads: list[str]
    grain_reexplore: bool
    candidate_grains: list[dict]
    active_grain_index: int
    tried_grains: list[dict]
    best_result_snapshot: dict
    reflection_strategy: str
    skip_join_guardrail: bool
    fallback_attempted: bool
    fallback_source: str
    fallback_trace: dict
    direct_simple_nlsql_fallback: bool  # router: KB unpublished / MetaKB → simple-nlsql
    direct_fallback_reason: str         # kb_unpublished | metakb_catalog

    # ── Jev fallback subgraph pipeline context ───────────────────────────────
    jev_pipeline_ctx: dict       # catalog/graph/phase outputs; must be in state schema
    jev_expanded_sentence: str
    jev_low_confidence_joins: bool
    jev_pipeline_summary: dict
