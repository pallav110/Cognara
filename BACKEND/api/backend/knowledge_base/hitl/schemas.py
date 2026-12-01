"""
Pydantic Schemas for Knowledge Base Human-in-the-Loop (HITL) Gates.

Establishes strict API contracts between Dev A (pipeline producer) and Dev B (API/UI consumer).
"""
from datetime import datetime
from typing import Any, Dict, List, Literal, Optional, Set, Union, get_args
from pydantic import BaseModel, Field, field_serializer, field_validator, model_validator


class RunPlan(BaseModel):
    model_config = {"extra": "allow"}

    plan_version: Literal[1] = 1
    mode: Literal["fresh", "ddl_update", "doc_update", "value_update", "no_op", "no-op"] = Field(
        default="fresh",
        description="Execution mode: fresh | ddl_update | doc_update | value_update | no_op",
    )
    # Tables whose sampled kb_values should be replaced (ddl_update / value_update)
    affected_tables: List[str] = Field(
        default_factory=list,
        description="Tables to re-sample / replace in kb_values",
    )
    schema_fingerprint: str = Field(default="", description="Hash fingerprint of current schema snapshot")
    changed_tables: Set[str] = Field(default_factory=set, description="Tables added or modified")
    changed_columns: Dict[str, Set[str]] = Field(default_factory=dict, description="Columns added or modified per table")
    modified_columns: Dict[str, Set[str]] = Field(default_factory=dict, description="Existing columns whose type/nullability changed")
    deleted_tables: Set[str] = Field(default_factory=set, description="Tables dropped")
    deleted_columns: Dict[str, Set[str]] = Field(default_factory=dict, description="Columns dropped per table")
    changed_relationships: List[Dict[str, Any]] = Field(
        default_factory=list,
        description="Added or removed schema relationships, with a change field",
    )
    changed_document_hashes: Set[str] = Field(default_factory=set, description="New/changed document content hashes")
    deleted_document_hashes: Set[str] = Field(default_factory=set, description="Deleted document content hashes")
    affected_record_keys: Set[str] = Field(default_factory=set, description="Record keys requiring recompute")
    reused_record_keys: Set[str] = Field(default_factory=set, description="Current record keys to reuse without changes")

    # Legacy / compatibility fields
    new_tables: List[str] = Field(default_factory=list, description="Tables added since last run")
    new_columns: Dict[str, List[str]] = Field(default_factory=dict, description="Columns added per table")
    new_doc_hashes: Dict[str, str] = Field(default_factory=dict, description="Uploaded SOP documents {fname: hash}")
    deleted_doc_hashes: List[str] = Field(default_factory=list, description="Deleted SOP document hashes")
    snapshot: Dict[str, Any] = Field(default_factory=dict, description="Current schema snapshot")

    @field_validator("mode", mode="before")
    @classmethod
    def _normalize_mode(cls, v: Any) -> str:
        if v == "no-op":
            return "no_op"
        return str(v) if v else "fresh"

    @field_serializer(
        "changed_tables",
        "deleted_tables",
        "changed_document_hashes",
        "deleted_document_hashes",
        "affected_record_keys",
        "reused_record_keys",
    )
    def _serialize_sets(self, value: Set[str]) -> List[str]:
        return sorted(value)

    @field_serializer("changed_columns", "modified_columns", "deleted_columns")
    def _serialize_set_maps(self, value: Dict[str, Set[str]]) -> Dict[str, List[str]]:
        return {key: sorted(items) for key, items in value.items()}


class Stage1MetadataAccess(BaseModel):
    model_config = {"extra": "forbid"}

    tables: Literal[True]
    columns: Literal[True]
    # Relational sources require keys=True; MongoDB / file sources prove
    # tables+columns only (no FK catalog) and may legitimately be False.
    keys: bool
    comments: bool


class Stage0MetadataAccess(BaseModel):
    model_config = {"extra": "forbid"}

    tables: bool
    columns: bool
    keys: bool
    comments: bool


class Stage0ProbeDetails(BaseModel):
    model_config = {"extra": "forbid"}

    reachability: Literal["passed", "failed", "not_run"]
    read_only: Literal["passed", "failed", "not_run"]
    metadata: Literal["passed", "failed", "not_run"]
    timeout: Literal["passed", "fallback", "failed", "not_run"]


class Stage0CapabilityProfile(BaseModel):
    """Durable, secret-free result of one live connection preflight."""

    model_config = {"extra": "forbid"}

    profile_id: str
    profile_version: Literal[1] = 1
    company_code: str
    connection_id: int
    created_by: int
    verified_at: datetime
    expires_at: datetime
    connection_config_fingerprint: str
    status: Literal["ready", "blocking"]
    blocking_reason: Optional[str] = None
    dialect: str
    server_version: Optional[str] = None
    read_only_verified: bool
    supports_source_comments: bool
    supports_statement_timeout: bool
    timeout_strategy: Literal[
        "connector_capability", "application_timeout"
    ] = "connector_capability"
    metadata_access: Stage0MetadataAccess
    connection_health: Literal["ready", "blocking"]
    probe_details: Stage0ProbeDetails
    diagnostic: Optional[str] = None


class Stage1CapabilityProfile(BaseModel):
    model_config = {"extra": "forbid"}

    profile_id: str
    profile_version: Literal[1] = 1
    verified_at: datetime
    expires_at: datetime
    dialect: str
    read_only_verified: Literal[True]
    supports_source_comments: bool
    supports_statement_timeout: bool
    metadata_access: Stage1MetadataAccess
    connection_health: Literal["ready"]


class Stage1Configuration(BaseModel):
    model_config = {"extra": "forbid"}

    value_grounding_enabled: bool
    profile_limits: Dict[str, Any] = Field(default_factory=dict)
    timeout_strategy: Literal[
        "connector_capability", "application_timeout"
    ] = "connector_capability"
    schema_snapshot_version: Literal[2] = 2


class Stage1RunSnapshot(BaseModel):
    """Secret-free, immutable inputs that make a Stage 1 run reproducible."""

    model_config = {"extra": "forbid"}

    snapshot_version: Literal[1] = 1
    created_at: datetime
    company_code: str
    connection_id: int
    created_by: int
    capability_profile: Stage1CapabilityProfile
    configuration: Stage1Configuration
    execution_plan: RunPlan
    execution_plan_checksum: str


# =============================================================================
# Governed HITL Clarification Schemas (New Pipeline Architecture)
# =============================================================================

GateType = Literal["join_clarification", "semantic_clarification"]
AnswerAction = Literal["select", "accept_recommendation", "provide", "reject", "confirm_all", "reject_all", "flag_wrong", "other"]


class ClarificationOption(BaseModel):
    option_id: str = Field(..., description="Unique ID for this option")
    label: str = Field(..., description="Display label for UI rendering")
    value: Dict[str, Any] = Field(..., description="Structured option payload, e.g. {'right_table': 'x', 'right_column': 'y'}")
    evidence: Dict[str, Any] = Field(default_factory=dict, description="Supporting evidence vector for candidate")
    rank: int = Field(default=0, description="Deterministic rank after evidence-based sorting (1 = highest)")
    is_recommended: bool = Field(default=False, description="Whether this option is the recommended choice")
    recommendation_reason: Optional[str] = Field(default=None, description="Short explanation of why this option is recommended")


class InputContract(BaseModel):
    allow_option_ids: List[str] = Field(default_factory=list, description="Whitelisted option_ids that may be selected")
    allow_structured_value: bool = Field(default=False, description="Whether custom structured value input is allowed")
    schema_name: Optional[str] = Field(default=None, description="Pydantic schema name for custom input validation")
    allow_other: bool = Field(default=True, description="Whether the 'Other' custom text path is enabled")
    other_input_type: str = Field(default="text", description="Input type for 'Other' path (e.g. 'text', 'textarea')")
    other_max_length: int = Field(default=1000, description="Maximum character length for 'Other' text input")


class ClarificationQuestion(BaseModel):
    question_id: str = Field(..., description="Deterministic unique question identifier")
    run_id: str = Field(..., description="Scoped pipeline run ID")
    gate: GateType = Field(..., description="HITL gate type")
    round: int = Field(default=1, description="Clarification round number")
    domain: str = Field(..., description="Domain e.g. 'relationship', 'metric', 'kpi', 'glossary'")
    subject_key: str = Field(..., description="Target entity or record key being disputed")
    claim_id: Optional[str] = Field(default=None, description="Disputed source claim ID if applicable")
    linked_kind: Optional[Literal["entity", "relationship", "rule"]] = Field(default=None, description="Linked staged record model type")
    linked_id: Optional[int] = Field(default=None, description="Primary key of linked staged row")
    linked_ids: Optional[List[int]] = Field(default=None, description="Multiple linked record IDs for multi_target questions")
    blocking: bool = Field(default=True, description="Whether this question blocks gate progression")
    finding_code: str = Field(..., description="Validator finding code e.g. 'multiple_valid_targets', 'invalid_endpoint'")
    question_text: str = Field(..., description="Human-readable clarification prompt")
    why_this_matters: Optional[str] = Field(
        default=None,
        description="Business impact of this choice (rankings, grain, contribution)",
    )
    evidence_summary: Optional[str] = Field(
        default=None,
        description="Short evidence blurb for reviewers (deprecated fields, linkage, etc.)",
    )
    doc_claim: Optional[str] = Field(default=None, description="Original document claim excerpt if any")
    source_excerpt: Optional[str] = Field(default=None, description="Source context snippet")
    schema_reality: Dict[str, Any] = Field(default_factory=dict, description="Snapshot catalog context for question")
    options: List[ClarificationOption] = Field(default_factory=list, description="List of pre-validated options")
    input_contract: InputContract = Field(..., description="Validation contract for answer submission")
    recommended_option_id: Optional[str] = Field(default=None, description="Option ID of the recommended choice")
    recommendation_source: Optional[str] = Field(default=None, description="Source of recommendation: 'lite_llm' or 'deterministic_fallback'")
    recommendation_confidence: Optional[float] = Field(default=None, description="Confidence score of the recommendation (0.0 to 1.0)")
    recommendation_reason: Optional[str] = Field(default=None, description="Short management-friendly explanation of the recommendation")


class ClarificationAnswer(BaseModel):
    model_config = {"extra": "forbid"}

    question_id: str = Field(..., description="ID of question being answered")
    action: AnswerAction = Field(..., description="Action taken: 'select' | 'accept_recommendation' | 'provide' | 'reject' | 'confirm_all' | 'reject_all' | 'flag_wrong' | 'other'")
    chosen_option_id: Optional[str] = Field(default=None, description="Option ID if action is 'select' or 'accept_recommendation'")
    structured_value: Optional[Dict[str, Any]] = Field(default=None, description="Structured payload if action is 'provide'")
    rejected: Optional[List[Dict[str, Any]]] = Field(default=None, description="List of rejected targets if action is 'flag_wrong'")
    other_text: Optional[str] = Field(default=None, description="Free-text answer when action is 'other'")


class ClarificationAnswerBatch(BaseModel):
    model_config = {"extra": "forbid"}

    answers: List[ClarificationAnswer] = Field(..., description="Batch of clarification answers submitted atomically")


class FinalReviewDecision(BaseModel):
    model_config = {"extra": "forbid"}

    item_id: Optional[str] = Field(default=None, description="Stable item id from GET /review (preferred)")
    record_key: Optional[str] = Field(
        default=None,
        description="Record key from GET /review; optional when item_id is set",
    )
    action: Literal["approve", "edit", "reject"] = Field(..., description="Action: 'approve' | 'edit' | 'reject'")
    patch: Optional[Dict[str, Any]] = Field(default=None, description="Patch attributes if action is 'edit'")

    @model_validator(mode="after")
    def _require_item_id_or_record_key(self) -> "FinalReviewDecision":
        if not self.item_id and not (self.record_key or "").strip():
            raise ValueError("Either item_id or record_key is required")
        return self


class FinalReviewSubmission(BaseModel):
    model_config = {"extra": "forbid"}

    decisions: List[FinalReviewDecision] = Field(..., description="List of final review decisions")
    snapshot_built_at: Optional[str] = Field(
        default=None,
        description="Optional built_at from GET /review snapshot; rejects submit when snapshot changed.",
    )
    bulk_reject_pending: bool = Field(
        default=False,
        description="When true (with bulk_reject_confirmed), server rejects all actionable pending snapshot rows not already decided.",
    )
    bulk_reject_confirmed: bool = Field(
        default=False,
        description="Must be true when using bulk_reject_pending or bulk_reject_item_ids (audit / safety).",
    )
    bulk_reject_reason: Optional[str] = Field(
        default=None,
        max_length=500,
        description="Optional human-readable reason stored in plan_json audit.",
    )
    bulk_reject_exclude_item_ids: List[str] = Field(
        default_factory=list,
        description="item_id values to skip during bulk reject pending.",
    )
    bulk_reject_exclude_business_confirmation: bool = Field(
        default=True,
        description="When true, bulk reject pending skips requires_business_confirmation rows.",
    )
    bulk_reject_item_ids: Optional[List[str]] = Field(
        default=None,
        description="When set, bulk reject applies only to these item_id values (still requires bulk_reject_confirmed).",
    )


# =============================================================================
# Gate 2 Semantic Domain Input Models (used by PATCHERS to parse structured_value)
# =============================================================================


class ExplicitNonePolicy(BaseModel):
    model_config = {"extra": "forbid"}

    mode: Literal["none"]
    reason: str = Field(..., min_length=1)


class MetricFormulaInput(BaseModel):
    model_config = {"extra": "forbid"}

    corrected_formula_sql: Optional[str] = Field(default=None, description="User-corrected SQL formula expression")
    metric_name: Optional[str] = None
    synonyms: Optional[List[str]] = None
    aggregation: Optional[str] = None
    base_entity: Optional[str] = None
    entity_grain: Optional[str] = None
    valid_dimensions: Optional[List[str]] = None
    default_filters: Optional[Union[List[Dict[str, Any]], ExplicitNonePolicy]] = None
    exclusions: Optional[Union[List[Dict[str, Any]], ExplicitNonePolicy]] = None
    time_field: Optional[str] = None
    time_basis: Optional[str] = None
    currency: Optional[str] = None
    unit: Optional[str] = None
    null_handling: Optional[Literal["skip_nulls", "treat_as_zero", "propagate"]] = None
    duplicate_handling: Optional[str] = None
    definition_owner: Optional[str] = None
    evidence_ids: Optional[List[str]] = None
    validation_cases: Optional[List[Dict[str, Any]]] = None

    @model_validator(mode="after")
    def require_a_metric_patch(self):
        if not self.model_fields_set:
            raise ValueError("At least one governed metric field is required")
        return self


class GlossaryDefinitionInput(BaseModel):
    model_config = {"extra": "forbid"}

    term: str = Field(..., description="Glossary term name")
    definition: str = Field(..., description="Term definition text")
    synonyms: List[str] = Field(default_factory=list, description="Alternative terms or synonyms")
    scope: Optional[str] = Field(default=None, description="Domain or functional scope")


class BusinessRuleInput(BaseModel):
    model_config = {"extra": "forbid"}

    condition: str = Field(..., description="Rule condition expression")
    outcome: str = Field(..., description="Rule outcome or action")
    scope: Optional[str] = Field(default=None, description="Business area or table scope")
    exceptions: List[str] = Field(default_factory=list, description="Known exception conditions")


class KpiBindingInput(BaseModel):
    model_config = {"extra": "forbid"}

    linked_metric_record_key: str = Field(..., description="Record key of the metric this KPI binds to")
    target_value: Optional[str] = Field(default=None, description="Target or threshold value")
    unit: Optional[str] = Field(default=None, description="Unit of measurement")
    period: Optional[str] = Field(default=None, description="Time period (e.g. monthly, quarterly)")


class RoleMappingInput(BaseModel):
    model_config = {"extra": "forbid"}

    role: str = Field(..., description="Role name or identifier")
    affected_tables: List[str] = Field(default_factory=list, description="Tables this role governs")
    affected_rule_keys: List[str] = Field(default_factory=list, description="Rule record keys this role governs")


class FlowStateInput(BaseModel):
    model_config = {"extra": "forbid"}

    process_name: str = Field(..., description="Business process name")
    state: str = Field(..., description="State or step within the process")
    transition: Optional[str] = Field(default=None, description="Transition to next state")
    triggering_condition: Optional[str] = Field(default=None, description="Condition that triggers this transition")


class MandatoryFilterInput(BaseModel):
    model_config = {"extra": "forbid"}

    condition: str = Field(..., description="Mandatory filter condition SQL expression")
    target_table: Optional[str] = Field(default=None, description="Target table name")
    scope: Optional[str] = Field(default=None, description="Filter scope or business area")


class DerivedLogicInput(BaseModel):
    model_config = {"extra": "forbid"}

    expression_sql: str = Field(..., description="Derived logic expression SQL")
    referenced_keys: List[str] = Field(default_factory=list, description="Referenced metric or rule record keys")
    target_table: Optional[str] = Field(default=None, description="Target table name")


class RelationshipSemanticInput(BaseModel):
    model_config = {"extra": "forbid"}

    left_table: str = Field(..., description="Left source table")
    left_column: str = Field(..., description="Left source column")
    right_table: str = Field(..., description="Right target table")
    right_column: str = Field(..., description="Right target column")
    relationship_type: Optional[str] = Field(default="USER_CONFIRMED", description="Relationship type classifier")
    companion_predicates: Optional[List[str]] = Field(default_factory=list, description="Companion predicates e.g. company_code filter")



# =============================================================================
# Legacy Gate 1 & Gate 2 Adapters (Preserved temporarily for existing callers)
# =============================================================================

class JoinCandidate(BaseModel):
    right_table: str = Field(..., description="Target candidate table name")
    right_column: str = Field(..., description="Target candidate column name")
    confidence: float = Field(..., description="Heuristic or model confidence score")
    reason: str = Field(..., description="Explanation of why this candidate was proposed")


QuestionKind = Literal[
    "low_confidence",
    "type_mismatch",
    "multi_target",
    "orphan",
    "disagreement",
]
VALID_QUESTION_KINDS = frozenset(get_args(QuestionKind))


class JoinQuestion(BaseModel):
    question_id: str = Field(..., description="Unique ID for this clarification question")
    left_table: str = Field(..., description="Source table being joined")
    left_column: str = Field(..., description="Source column being joined")
    candidate_targets: List[JoinCandidate] = Field(..., description="List of proposed candidate joins")
    question_kind: QuestionKind = Field(default="low_confidence", description="Reason this join needs human clarification")


class JoinAnswer(BaseModel):
    question_id: str = Field(..., description="ID of the question being answered")
    action: str = Field(..., description="Action taken: 'confirm' | 'override' | 'not_a_join'")
    chosen: Optional[Dict[str, str]] = Field(
        default=None,
        description="Chosen join target when action is 'confirm' or 'override', e.g. {'right_table': 'users', 'right_column': 'id'}"
    )


class ApprovalItem(BaseModel):
    item_id: str = Field(..., description="Unique deterministic identifier for the proposed item")
    domain: str = Field(..., description="Domain: 'table' | 'column' | 'join' | 'metric' | 'kpi' | 'business_rule' | 'glossary'")
    technical_name: str = Field(..., description="Technical identifier e.g. table.column or metric_name")
    source_comment: Optional[str] = Field(default=None, description="Original schema comment or DDL text if any")
    technical_description: Optional[str] = Field(default=None, description="Deterministic technical truth")
    ai_proposed_description: Optional[str] = Field(default=None, description="Non-authoritative LLM proposal")
    business_description: Optional[str] = Field(default=None, description="Working governed interpretation")
    approved_description: Optional[str] = Field(default=None, description="Authoritative human-approved value")
    description_source: Optional[str] = Field(default=None, description="Selected description provenance")
    description_confidence: Optional[float] = Field(default=None, description="Confidence for the selected provenance")
    evidence_ids: List[str] = Field(default_factory=list, description="Evidence supporting the proposal")
    confidence: float = Field(default=1.0, description="Extraction confidence score")
    evidence: Optional[Dict[str, Any]] = Field(default=None, description="Supporting evidence: source doc, reasoning, tags")
    is_recommended: bool = Field(default=True, description="Table Recommender score >= threshold flag")
    review_required: bool = Field(default=True, description="Flag indicating whether human review is required")
    actions: List[str] = Field(
        default_factory=lambda: ["approve", "edit", "reject"],
        description="Allowed human actions for UI rendering"
    )


class ApprovalSection(BaseModel):
    required: List[ApprovalItem] = Field(default_factory=list, description="Items that require explicit decision before proceeding")
    optional: List[ApprovalItem] = Field(default_factory=list, description="Low-risk or high-confidence items that default to approved")


class SingleDecision(BaseModel):
    item_id: str = Field(..., description="ID of the approval item")
    action: str = Field(..., description="Action: 'approve' | 'edit' | 'reject'")
    edited_value: Optional[str] = Field(default=None, description="User overridden text if action is 'edit'")


class ApprovalSubmission(BaseModel):
    decisions: List[SingleDecision] = Field(..., description="List of user approval decisions")


# =============================================================================
# API Wrapper Schemas
# =============================================================================

class PendingQuestionsResponse(BaseModel):
    run_id: str
    company_code: str
    connection_id: int
    gate: str
    questions: List[Dict[str, Any]]


class QueueAnswerRequest(BaseModel):
    run_id: str
    gate: str
    answers: List[Dict[str, Any]]


class QueueAnswerResponse(BaseModel):
    run_id: str
    status: str
    answered_count: int


# =============================================================================
# Pipeline Orchestration & Control Flow Schemas
# =============================================================================


class PipelineSegmentResult(BaseModel):
    status: str = Field(..., description="'waiting_for_input' | 'completed' | 'error'")
    next_gate: Optional[str] = Field(default=None, description="'join_clarification' | 'approval_gate' | None")
    gate_has_items: bool = Field(default=True, description="True if gate queue has items to review")
    sse_events_emitted: int = Field(default=0, description="Count of SSE progress events sent")
    error: Optional[str] = Field(default=None, description="Error details if status is error")


SegmentResult = PipelineSegmentResult
