"""Outer-graph state for POST /simple-nl-sql/stream (Phase 4)."""

from __future__ import annotations

from typing import Any, Optional

from typing_extensions import TypedDict


class SimpleNLSQLState(TypedDict, total=False):
    # ── Core inputs (shared with nlsql reused nodes) ─────────────────────────
    query: str
    explorer_question: str  # enriched question; empty on standalone path → use query
    connection_id: str
    connection_error: Optional[str]
    company_code: str
    user_id: str
    user_name: str
    user_localtime: str
    user_tz: str
    db_session_id: int
    chat_history: list
    sql_only: bool
    run_sql: Optional[str]
    bypass_interrupts: bool

    # ── Classification / intent (phase1 + mini_explainer) ────────────────────
    intent_classification: dict
    follow_up_type: str
    structured_intent: dict
    intent_needs_refresh: bool
    intent_refresh_complete: bool
    mini_explainer_pending_clarification: dict
    mini_explainer_pending_intent_clarification: dict
    response_style: str
    user_tone: str
    greeting_context: str

    # ── RBAC + dialect (resolved in router before pin) ───────────────────────
    effective_tables: list[str]
    available_tables: list[str]
    sql_dialect: str
    db_type: str

    # ── Grounding adapter fields (from observed_catalog, not clerk joins) ────
    grounded_tables: list[str]
    column_context: dict[str, list[str]]
    join_conditions: list
    join_proofs: dict
    assembled_context: Any
    schema_commitments: list
    skip_join_guardrail: bool

    # ── SQL generation + validation ──────────────────────────────────────────
    generated_sql: str
    sql_explanation: str
    sql_hypothesis: dict
    sql_retry_count: int
    validation_passed: bool
    validation_errors: list[str]
    join_guardrail_blocked: bool

    # ── Execution + reflection ───────────────────────────────────────────────
    query_result: list
    execution_error: Optional[str]
    raw_execution_error: Optional[str]
    rows_count: int
    reflection_count: int
    reflection_feedback: list[str]
    reflection_decision: str
    reflection_strategy: str

    # ── Grain trial (path switching Phase A) ─────────────────────────────────
    candidate_grains: list[dict]
    active_grain_index: int
    tried_grains: list[dict]
    best_result_snapshot: dict

    # ── Response ───────────────────────────────────────────────────────────
    response_type: str
    chart_spec: Optional[dict]
    final_response: str
    response_mode: str
    claim_verification: dict

    # ── Meta / learning (meta_agent branches) ──────────────────────────────
    meta_route: str
    extracted_rule: str
    learning_type: str

    # ── Simple NL-SQL explorer fields ────────────────────────────────────────
    snapshot_id: str
    catalog_source: str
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
    grounded_evidence: dict
