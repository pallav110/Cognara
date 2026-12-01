from __future__ import annotations

from typing import Literal, TypedDict, Optional

try:
    from typing import NotRequired  # py3.11+
except ImportError:  # pragma: no cover
    from typing_extensions import NotRequired
from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Query-Aware Retrieval Types
# ---------------------------------------------------------------------------

# TransformedQueries maps record_type -> transformed retrieval phrase
# Used by KBAdapter methods to receive type-specific search queries
TransformedQueries = dict[str, str]


# ---------------------------------------------------------------------------
# LearningCheckResult — structured output from the learning_classifier_node
# ---------------------------------------------------------------------------

class LearningCheckResult(BaseModel):
    """LLM-structured output from the learning_classifier_node.

    Classifies whether the user message is a TEACHING (persistent rule/definition),
    a CONVERSATIONAL (out-of-scope, general knowledge), a COMPANY QUERY (asking about
    the organization itself), or a QUERYING (data retrieval) message.
    """
    is_learning: bool = Field(
        description="True if the message is a teaching/instruction about future behaviour; False if it's a data retrieval request or conversational."
    )
    is_conversational: bool = Field(
        default=False,
        description="True if the message is a general knowledge/conversational question unrelated to the database (e.g., weather, time, general facts). False for teaching or database queries.",
    )
    is_company_query: bool = Field(
        default=False,
        description="True if the user is asking about their organization/company itself (e.g., 'What is Maven?', 'Tell me about this organization'). False for all other query types.",
    )
    confidence: Literal["high", "medium", "low"] = Field(
        default="high",
        description="Classifier confidence in this decision.",
    )
    learning_type: Literal[
        "table_mapping",      # "if I ask about X, use Y table"
        "term_definition",    # "remember that X means Y column"
        "sort_rule",          # "when I say top customers, order by revenue DESC"
        "source_correction",  # "X data comes from the transactions table, not sales"
        "filter_rule",        # "always exclude cancelled records"
        "none",               # it's a query or conversational — not a teaching message
    ] = Field(
        default="none",
        description="What kind of learning message this is; 'none' for queries or conversational.",
    )
    extracted_rule: str = Field(
        default="",
        description="Normalized rule text in plain English, for future persistence. Empty for queries and conversational.",
    )


# ---------------------------------------------------------------------------
# Unified Router Decision — single structured output replacing 4 separate LLM calls
# ---------------------------------------------------------------------------

class RouterDecision(BaseModel):
    """Unified routing decision from a single LLM classifier call.

    Replaces 4 separate LLM calls:
    1. _run_llm_classifier (learning vs conversational vs data)
    2. classify_conversation_route (meta vs follow-up vs new query)
    3. classify_follow_up_type_llm (repeat/refine/extend vs new)
    4. _classify_greeting (conversational/platform_help/informational/data)
    """
    intent: Literal[
        "time_date",       # "what time is it", "what's today's date"
        "conversational",   # greetings, small talk, "who are you", "how are you"
        "informational",    # "what tables do you have", "what metrics can you calculate"
        "meta",             # explain prior turn, why this SQL, etc.
        "learning",         # teaching/instruction messages
        "platform_help",    # how to use the UI, navigation, features
        "company_info",     # asking about the organization itself (e.g., "What is Maven?")
        "data_query",       # actual data retrieval queries
    ] = Field(
        description="Primary intent classification — what does the user want?",
    )
    follow_up_type: Literal["new", "refine", "extend", "repeat"] | None = Field(
        default="new",
        description="Relationship to prior turn: new=unrelated, refine=same metric changed filters, extend=same metric changed entities, repeat=identical/rephrased",
    )
    meta_route: str | None = Field(
        default=None,
        description="If intent='meta', the specific meta route: 'meta_explain', 'meta_sql', 'meta_chart', 'meta_tables', etc.",
    )
    needs_db: bool = Field(
        default=True,
        description="Whether this query needs DB context loaded. False for greetings, time_date, simple conversational.",
    )
    needs_clarification: bool = Field(
        default=False,
        description="Whether the query is ambiguous and needs user clarification before proceeding.",
    )
    complexity: Literal["simple", "moderate", "complex"] = Field(
        default="moderate",
        description="Estimated complexity: simple=single table clear query, moderate=2-3 tables, complex=4+ tables or ambiguous.",
    )
    is_learning: bool = Field(
        default=False,
        description="Whether this is a teaching/instruction message (legacy field for backward compatibility).",
    )
    is_company_query: bool = Field(
        default=False,
        description="Whether this is a query about the organization itself (e.g., 'What is Maven?', 'Tell me about this company').",
    )
    learning_type: str = Field(
        default="none",
        description="Type of learning message if is_learning=True: table_mapping, term_definition, sort_rule, etc.",
    )
    extracted_rule: str = Field(
        default="",
        description="Normalized rule text if is_learning=True.",
    )
    confidence: Literal["high", "medium", "low"] = Field(
        default="high",
        description="Classifier confidence in this decision.",
    )
    answers_pending_question: bool = Field(
        default=False,
        description=(
            "True when there is an open pending_open_question from the last explainer turn "
            "AND the user's message directly answers that specific question "
            "(e.g. 'by day', 'monthly breakdown', 'yes that one'). "
            "False when the user ignores the question and asks something new, or when there "
            "is no pending question at all."
        ),
    )

# ---------------------------------------------------------------------------
# KB result TypedDicts
# Field names match kb_layer1_knowledge_base payload keys exactly.
# ---------------------------------------------------------------------------

class KBTableResult(TypedDict):
    table: str
    table_type: str            # "transactional" | "dimensional" | "fact" | "unknown"
    business_purpose: str
    confidence: float
    primary_key: list[str]     # PK column names from DDL or inferred
    pk_source: str             # "ddl" | "inferred" | "none"
    foreign_keys: list[dict]   # [{column, ref_table, ref_column}, ...]
    has_status_column: bool    # table has a status/state discriminator column
    has_time_columns: bool     # table has temporal columns (date/datetime)
    row_grain: NotRequired[dict]  # technical row identity and confidence
    entity_type: NotRequired[str]   # agent1 inferred type: "GenericTable"|"Event"|"Product"|"Transaction"|... | ""
    is_cruft: NotRequired[bool]     # agent1 flag: framework/internal table — exclude from SQL grounding
    score: NotRequired[float]  # Qdrant cosine similarity; absent for non-vector lookups


class KBColumnResult(TypedDict):
    table: str
    column: str
    datatype: str
    role: str                  # "identifier" | "metric" | "temporal" | "regular"
    aggregation: str           # "SUM" | "AVG" | "COUNT" | "NONE"
    null_handling: str         # "COALESCE" | "STRICT" | "IGNORE"
    is_primary: bool
    is_foreign: bool
    nullable: bool             # DDL-confirmed: True = column allows NULLs
    confidence: float
    semantic_label: NotRequired[str]   # agent2 LLM-assigned semantic label; "" when absent
    currency_like: NotRequired[bool]   # agent2 flag: column looks like a monetary value
    description: NotRequired[str]      # resolved business purpose/description of the column
    fingerprint: NotRequired[dict]     # Phase 2 statistical fingerprint (services/fingerprinter.py)
    distinct_count: NotRequired[int]   # number of distinct non-null sampled values
    numeric_range: NotRequired[list[float]]   # [min, max] of numeric sampled values
    numeric_avg: NotRequired[float]    # mean of numeric sampled values
    avg_length: NotRequired[float]     # mean length of sampled text values
    percent_email: NotRequired[float]  # fraction of samples matching an email address
    percent_url: NotRequired[float]    # fraction of samples matching a URL
    sample_values: NotRequired[list[str]]  # up to 6 low-cardinality sample values
    score: NotRequired[float]          # Qdrant cosine similarity; absent for exact-name lookups


class KBJoinResult(TypedDict):
    left_table: str
    right_table: str
    left_column: str
    right_column: str
    join_sql: str              # e.g. "orders.customer_id = customers.customer_id"
    cardinality_ratio: str     # e.g. "FK/INNER", "INFERRED/LEFT"
    edge_type: str             # "FK" | "INFERRED" | "SEMANTIC"
    join_type: str             # "INNER" | "LEFT" | "RIGHT"
    nullable: bool             # True if the join column allows NULLs (LEFT JOIN may be required)
    origin: NotRequired[str]            # "ddl" | "heuristic" | "llmparser" | "document"
    confidence: NotRequired[float]      # ingested confidence score from agent3
    flagged_for_review: NotRequired[bool]  # True for heuristic/LLM joins not confirmed by DDL
    confidence_reason: NotRequired[str]   # agent3 explanation of why this join was identified
    companion_predicates: NotRequired[list[Any]]  # companion filters/tenant rules
    relationship_semantics: NotRequired[dict[str, Any]]  # semantic metadata


class KBMetricResult(TypedDict):
    metric_name: str
    aggregation: str           # "sum" | "count" | "avg" | "count_distinct" | etc.
    column: str
    table: str
    business_impact: str       # sourced from agent5 structureddata["description"] — what the metric measures
    business_context: str      # sourced from agent5 structureddata["business_context"] — filter/join rules for the metric
    formula: str               # e.g. "subtotal - cost" — overrides column when present
    null_handling: str         # "COALESCE" | "IGNORE" | "STRICT"
    bound: bool                # True if column was schema-validated by agent5


class KBConstraintResult(TypedDict):
    table: str                 # "*" for global business rules
    column: str
    column_id: str             # "table.column" combined ref from agent4; "" when unresolved
    operator: str              # "=" | "IN" | ">=" | etc. | "global"
    bound: str                 # sql_fragment → joined values list → description fallback
    values: list[str]          # raw allowed-values list (empty for non-IN constraints)
    description: str           # verbatim business rationale stored by agent4
    business_context: str      # alias for description; kept for backward compatibility
    primary_entity: str        # business entity this constraint guards (may differ from table)
    requires_join_table: str   # table to JOIN when applying this constraint; "" if not needed
    requires_join_condition: str  # ON clause for that JOIN; "" if not needed
    record_type: str           # "constraint" | "business_rule"
    confidence: float          # ingested confidence score from agent4


class KBDerivedLogicResult(TypedDict):
    logic_id: str              # short snake_case identifier from agent6 (e.g. "active_proposal_status")
    description: str           # business explanation of what the logic computes and why
    business_rationale: str    # why this logic exists and what business problem it solves
    output_column: str         # table.column this logic produces; "" for rule-only logic
    bound: str                 # CASE WHEN expression or formula (stored as sql_case_when by agent6)
    affected_columns: list[str]  # resolved "table.column" references
    table: str                 # primary table — derived from affected_columns[0] or payload["tables"][0]
    has_unresolved: NotRequired[bool]          # True if any affected_columns couldn't be schema-validated
    unresolved_references: NotRequired[list[str]]  # column refs not found in schema at agent6 run time


class KBBusinessRuleResult(TypedDict):
    rule_id: str               # short snake_case identifier (e.g. "sales_rep_fk_rule")
    rule_type: str             # "access_control" | "data_quality" | "process_policy" | "calculation" | "classification" | "restriction" | "default_behavior" | "other"
    description: str           # verbatim business explanation — must not be paraphrased (contains FK names, SQL patterns)
    sql_hint: str              # SQL WHERE/CASE/JOIN fragment implementing the rule; "" if none
    affected_tables: list[str] # schema-validated table names the rule applies to
    affected_columns: list[str]  # schema-validated "table.column" references
    unknown_tables: list[str]  # table names in the rule that could not be schema-validated
    unknown_columns: list[str] # "table.column" refs that could not be schema-validated
    has_schema_binding: bool   # True if any valid tables or columns are present
    confidence: float          # ingested confidence score from agent7


class KBKpiResult(TypedDict):
    kpi_name: str
    description: str           # what this KPI measures and its strategic importance
    formula: str               # SQL expression combining metrics/logic; "" if unresolved
    table_context: str         # table(s) this KPI operates on; "unknown" when cross-table
    dependencies: list[str]    # resolved metric_name or logic_id names this KPI depends on
    unresolved_dependencies: list[str]  # dependency names agent10 could not resolve to a known metric/logic
    unresolved_columns: list[str]       # "table.column" refs in formula that could not be schema-validated
    has_unresolved: bool       # True if any deps or column refs could not be schema-validated
    confidence: float


class KBRoleMappingResult(TypedDict):
    role_name: str             # e.g. "manager", "owner", "approver"
    description: str           # full description of role responsibilities
    table: str                 # schema table containing the role column
    column: str                # column identifying/tracking this role (typically an ID)
    column_id: str             # "table.column" combined ref; "" when unbound
    match_type: str            # "exact" | "partial" | "semantic"
    bound: bool                # True if column was validated against schema
    confidence: float


class KBUserFlowResult(TypedDict):
    flow_name: str             # descriptive process name (e.g. "proposal_lifecycle")
    description: str           # business explanation of what the flow represents
    stages: list[dict]         # [{order, name, description, is_terminal, column_hint, column_hint_bound}, ...]
    stage_count: int           # total number of stages in this flow
    terminal_states: list[str] # final state values e.g. ["APPROVED", "REJECTED"] (uppercased)
    primary_table: str         # schema-validated table this flow operates on; "" if unbound
    primary_table_bound: bool  # True if primary_table was confirmed against schema by agent9
    status_column: str         # "table.column" tracking current stage; "" if unbound
    bound_stage_count: int     # number of stages whose column_hint was schema-validated
    has_schema_binding: bool   # True if any of primary_table / status_column / stage hints are validated
    confidence: float


class KBFeedbackInstructionResult(TypedDict, total=False):
    """Admin-approved instruction rule from feedback_instruction_{company_code}_{connection_id}.

    Written by upsert_feedback_instruction() on feedback acceptance (sourceagent='feedback_queue')
    or KB Chat RULE_NOTE persistence (sourceagent='playground').
    Retrieved by KBAdapter.get_feedback_instructions() and injected as DOMAIN RULES in context_assembler.
    """
    rule_text: str           # 2-3 line actionable business rule
    source_question: str     # original user question that surfaced the rule
    feedback_id: int | None  # MySQL feedback.id for audit trail; None for playground rules
    sourceagent: str         # "feedback_queue" | "playground"
    score: float             # cosine similarity to current chat query


class KBFeedbackSQLExampleResult(TypedDict, total=False):
    """Admin-approved SQL example from feedback_sql_example_{company_code}_{connection_id}.

    Written by upsert_feedback_sql_example() on feedback acceptance only.
    Retrieved by KBAdapter.get_feedback_sql_examples() and injected as APPROVED SQL EXAMPLES in context_assembler.
    """
    user_question: str       # original user question that triggered the feedback
    approved_sql: str        # admin-chosen corrected SQL
    rationale: str           # why this SQL approach was chosen
    strategy: str            # SQL strategy tags e.g. "join_pattern + aggregation + date_filtering"
    confidence: float | None # admin-assigned confidence score
    feedback_id: int         # MySQL feedback.id
    sourceagent: str         # always "feedback_queue"
    score: float             # cosine similarity to current chat query


class KBValueResult(TypedDict):
    """A stored distinct row value for a (table, column), used for entity/value grounding.

    Populated by the value-sampling ingestion step (knowledge_base/agents/agent_value_sampler.py)
    into the separate kb_values_{company_code}_{connection_id} collection — never mixed into the schema-metadata
    knowledge_base_{company_code}_{connection_id} collection, so ingestion issues here can't destabilize schema
    retrieval (grounding_node.py's table/column RRF search).
    """
    table: str
    column: str
    value: str                 # actual stored DB value, e.g. "Bangalore"
    score: NotRequired[float]  # Qdrant cosine similarity to the question's literal


class KBMandatoryFilterResult(TypedDict):
    """A non-negotiable business filter that must appear in EVERY query for the primary_table.

    Extracted from company SOP docs (any format: YAML default_filters, text "Mandatory SQL
    Filters" sections, JSON required_filters, etc.) and tagged by agent4 at ingestion time.
    Injected deterministically into assembled_context — never filtered by the synthesis LLM.
    """
    sql_fragment: str       # exact SQL condition: "proposals.parent_id IS NULL"
    description: str        # why this filter exists
    primary_table: str      # entity this filter guards ("proposals")
    filter_table: str       # table referenced in the condition (may differ from primary_table)
    requires_join: bool     # True if applying this filter needs a JOIN to another table
    join_table: str         # table to JOIN (empty string if requires_join is False)
    join_condition: str     # ON clause e.g. "proposals.group_fk = groups.group_id"


# ---------------------------------------------------------------------------
# IntentClassification — TypedDict for state storage
# ---------------------------------------------------------------------------

class IntentClassification(TypedDict):
    is_aggregation: bool
    is_temporal: bool
    is_join_heavy: bool
    needs_business_rules: bool
    needs_derived_logic: bool
    primary_tables_hint: list[str]
    needs_collaborative_planning: bool  # LLM decision — triggers clarification + plan approval loop
    complexity_reasoning: str           # LLM's rationale for the complexity decision
    is_meta_question: bool              # True when user asks ABOUT a prior turn, not a new data question
    meta_target_turn: Optional[int]     # turn_index to explain; None → most recent successful turn
    needs_clarification: bool           # True when query is ambiguous and needs user clarification
    ambiguity_reasoning: str            # Why clarification is needed (or why not)


# ---------------------------------------------------------------------------
# IntentClassification — Pydantic BaseModel for LLM structured output
# Keep field names identical to the TypedDict above.
# ---------------------------------------------------------------------------

class IntentClassificationModel(BaseModel):
    """LLM-structured-output version of IntentClassification."""
    is_aggregation: bool = False
    is_temporal: bool = False
    is_join_heavy: bool = False
    needs_business_rules: bool = True   # default True — safer to always apply rules
    needs_derived_logic: bool = False
    primary_tables_hint: list[str] = []
    needs_collaborative_planning: bool = False
    complexity_reasoning: str = ""
    is_meta_question: bool = False
    meta_target_turn: Optional[int] = None
    needs_clarification: bool = False
    ambiguity_reasoning: str = ""


# Safe default when LLM omits or returns invalid intent_classification
DEFAULT_INTENT: IntentClassification = {
    "is_aggregation": False,
    "is_temporal": False,
    "is_join_heavy": False,
    "needs_business_rules": True,
    "needs_derived_logic": False,
    "primary_tables_hint": [],
    "needs_collaborative_planning": False,
    "complexity_reasoning": "",
    "is_meta_question": False,
    "meta_target_turn": None,
    "needs_clarification": False,
    "ambiguity_reasoning": "",
}


# ---------------------------------------------------------------------------
# Dynamic Plan types — used by the new planning layer
# ---------------------------------------------------------------------------

class PlanStep(TypedDict):
    """A single step in the dynamic investigation plan (runtime, mutable)."""
    step_id: int
    tool_name: str          # key in TOOL_REGISTRY
    description: str        # human-readable description shown in the UI
    search_query: str       # primary search term / hint for KB tools
    reasoning: str          # why this step was added
    status: str             # "pending" | "running" | "done" | "failed"
    result_summary: str     # filled after execution
    plan_step_label: str    # user-facing short label (COMPLEX path); "" for SIMPLE (falls back to description)


class PlanStepSpec(BaseModel):
    """LLM-generated step specification (before execution status is added)."""
    tool_name: str = Field(description="Exact tool name from the catalogue")
    description: str = Field(description="One-sentence human-readable description for the UI")
    search_query: str = Field(default="", description="Primary search/discovery query for KB tools; leave empty for schema_fetch, join_discovery, mandatory_filter, schema_graph_analysis")
    reasoning: str = Field(description="Why this step is needed for answering the user's query")


class StructuredIntent(BaseModel):
    """Structured breakdown of a user's query intent, produced by the planner."""
    metric: str = Field(description="What metric or data to retrieve, e.g. 'total proposal value', 'customer count'")
    dimensions: list[str] = Field(default_factory=list, description="Group-by dimensions, e.g. ['stage', 'owner']")
    filters: list[str] = Field(default_factory=list, description="Filter conditions, e.g. ['status = active', 'created in last 30 days']")
    time_range: str = Field(default="", description="Time scope if any, e.g. 'last 30 days', 'Q1 2024'")
    key_entities: list[str] = Field(default_factory=list, description="Business entities and table names involved, e.g. ['proposals', 'mv_proposals']")
    complexity: Literal["simple", "moderate", "complex"] = Field(default="moderate", description="Query complexity: simple=single table, moderate=2-3 tables, complex=4+ tables")
    intent_summary: str = Field(default="", description="1-2 sentence summary of the user's request")
    user_goal: str = Field(default="", description="The business motivation behind the query — WHY the user is asking, not a restatement of what they said. E.g. 'checking where deals are stalling in the pipeline', 'investigating a revenue drop', 'building a weekly report'")
    comparison_intent: str = Field(default="", description="What the user is comparing against, if any. E.g. 'vs last month', 'vs target', 'vs same period last year'. Empty string if no comparison is implied.")
    output_preference: Literal["number", "table", "trend", "ranking", "breakdown"] = Field(default="table", description="The type of answer the user probably expects: number=single KPI value, table=rows of data, trend=time series, ranking=top-N ordered list, breakdown=grouped/segmented view")


class DynamicPlan(BaseModel):
    """Full structured output from the dynamic planner LLM call."""
    chain_of_thought: str = Field(default="", description="Multi-sentence reasoning about what needs to be discovered and why. Shown to user in real time.")
    structured_intent: Optional[StructuredIntent] = Field(default=None, description="Structured breakdown of the query intent")
    steps: list[PlanStepSpec] = Field(default_factory=list, description="Ordered investigation steps, 2-9 items")
    intent_classification: IntentClassificationModel = Field(default_factory=IntentClassificationModel)


class ReflectionDecision(BaseModel):
    """LLM output from the reflector node."""
    action: str = Field(description="proceed | add_steps")
    gaps_found: str = Field(default="", description="Description of what gaps or missing context were identified")
    new_steps: list[PlanStepSpec] = Field(default_factory=list, description="Additional steps to add if action=add_steps")


class IntentAnalysis(BaseModel):
    """LLM output from the intent_analyzer node.

    Produced BEFORE the planner runs. Captures what the user is asking,
    the structured breakdown of that intent, coarse classification flags
    used downstream (aggregation / temporal / join-heavy / etc.), and
    optional clarification routing.
    """
    chain_of_thought: str = Field(
        default="",
        description="Multi-sentence reasoning about what the user is asking. Streamed live to the UI.",
    )
    structured_intent: Optional[StructuredIntent] = Field(
        default=None,
        description="Structured breakdown of the query intent.",
    )
    intent_classification: IntentClassificationModel = Field(
        default_factory=IntentClassificationModel,
        description="Coarse flags used by planner / reflector / validator.",
    )
    follow_up_type: Literal["new", "refine", "extend", "repeat"] = Field(
        default="new",
        description=(
            "Relationship to the most recent prior turn in this session. "
            "'new' = unrelated query; 'refine' = same metric with changed filters; "
            "'extend' = same metric with changed entities/limit/order; "
            "'repeat' = identical/rephrased question, reuse prior SQL verbatim."
        ),
    )
    session_goal: str = Field(
        default="",
        description=(
            "1-2 sentence synthesis of what the user is trying to accomplish in this session overall. "
            "Look at the last few turns in conversation history — what theme or investigation is the user pursuing? "
            "E.g. 'User is breaking down revenue performance across multiple dimensions, likely investigating a drop.' "
            "Empty string if this is the first turn or there is no conversation history."
        ),
    )


class PlanAdherenceVerdict(BaseModel):
    """LLM output from the validator node — confirms the generated SQL fulfils the plan's intent."""
    verdict: Literal["pass", "retry", "hard_fail"] = Field(
        description=(
            "pass = SQL satisfies the user intent and mandatory constraints. "
            "retry = fixable issue; sql_generator should retry with critical_issues as feedback. "
            "hard_fail = unrecoverable; route to response synthesizer with the reason."
        )
    )
    reason: str = Field(
        default="",
        description="Short explanation of the verdict.",
    )
    critical_issues: list[str] = Field(
        default_factory=list,
        description="Specific actionable issues the SQL generator must fix on retry. Empty when verdict=pass.",
    )


# ---------------------------------------------------------------------------
# Complex query collaboration types — clarification + plan approval loop
# ---------------------------------------------------------------------------

class ClarificationQuestion(BaseModel):
    """A single schema-grounded clarification question generated for a complex query."""
    question_id: str = Field(description="Short unique ID, e.g. 'q1', 'q2'")
    question_text: str = Field(description="The question to ask the user, referencing actual column/table names")
    question_type: Literal["single_choice", "multi_choice", "free_text"] = Field(
        default="single_choice",
        description="How the user should answer",
    )
    options: list[str] = Field(
        default_factory=list,
        description="Concrete options for single_choice / multi_choice questions",
    )


class ClarificationQuestionsOutput(BaseModel):
    """Full output from the clarification agent LLM call."""
    questions: list[ClarificationQuestion] = Field(
        default_factory=list,
        max_length=5,
        description="Schema-grounded clarification questions; empty list means no clarification needed",
    )
    reasoning: str = Field(
        default="",
        description="Why these questions are needed (or why none are needed)",
    )


class ComplexQueryPlanStep(BaseModel):
    """A single step in the complex query execution plan — generated by plan_generator."""
    tool_name: str = Field(description="Exact tool name from TOOL_REGISTRY")
    plan_step_label: str = Field(description="User-facing short title, e.g. 'Fetch schema for orders'")
    description: str = Field(description="One-sentence human-readable description for the UI")
    search_query: str = Field(default="", description="Search phrase for KB tools; leave empty for schema/join steps")
    reasoning: str = Field(default="", description="Why this step is needed for the user's query")


class ComplexQueryPlanOutput(BaseModel):
    """Full output from a plan_generator LLM call — markdown + steps always generated together."""
    business_plan_markdown: str = Field(
        description="Human-readable plan in the specified markdown format shown to the user for approval",
    )
    steps: list[ComplexQueryPlanStep] = Field(
        description="Ordered execution steps that map 1:1 to the Investigation Steps in business_plan_markdown",
    )
    plan_changes_summary: list[str] = Field(
        default_factory=list,
        description="Bullet list of what changed vs the prior plan (populated on revision passes only)",
    )


class TableSelection(BaseModel):
    """LLM output from the table selector step inside kb_table_search.

    The selector reconciles raw KB hits, column-signal tables, and mandatory-filter
    primary tables into a final grounded set using domain reasoning.
    """
    selected_tables: list[str] = Field(
        default_factory=list,
        description="Exact table names chosen from the Available Tables list. Empty when no table is a good fit.",
    )
    confidence: str = Field(
        default="medium",
        description="high | medium | low — how confident the selection is",
    )
    reasoning: str = Field(
        default="",
        description="Brief explanation of which signals drove the selection (KB profiles vs. column signals vs. primary tables)",
    )
