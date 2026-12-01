"""Pydantic contracts for schema explorer tools (Phase 1+)."""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

SearchField = Literal["table", "column", "comment", "type", "constraint", "enum", "index"]
RelationshipAuthority = Literal[
    "declared_fk",
    "suffix_pk_type",
    "role_comment",
    "shared_business_key",
    "bridge_composition",
    "model_hypothesis",
]

MAX_SEARCH_HITS = 40
MAX_SEARCH_PAYLOAD_BYTES = 8 * 1024


class SearchHit(BaseModel):
    table: str
    column: Optional[str] = None
    field: str
    snippet: str
    score: int
    reasons: list[str] = Field(default_factory=list)
    evidence_id: str
    line_number: int


class SearchResponse(BaseModel):
    ok: bool = True
    pattern: str
    hits: list[SearchHit] = Field(default_factory=list)
    truncated: bool = False
    message: Optional[str] = None
    error_code: Optional[str] = None
    fingerprint: Optional[str] = None

    def to_tool_content(self) -> str:
        """Serialize for LangChain ToolMessage wiring in Phase 3."""
        if not self.ok:
            return (
                f'{{"ok": false, "error_code": "{self.error_code}", '
                f'"message": {self.message!r}}}'
            )
        return self.model_dump_json()


class ParsedColumnSummary(BaseModel):
    name: str
    data_type: str
    nullable: bool = True
    comment: Optional[str] = None


class ReadRelationship(BaseModel):
    constraint: str
    to_table: str
    pairs: list[list[str]] = Field(default_factory=list)
    authority: RelationshipAuthority = "declared_fk"


class SafeValueHint(BaseModel):
    column: str
    values: list[str] = Field(default_factory=list)
    has_more: bool = False


class ReadResponse(BaseModel):
    ok: bool = True
    table: str
    display_name: Optional[str] = None
    create_ddl: str = ""
    typed: bool = False
    evidence_id: str = ""
    snapshot_id: str = ""
    primary_key: list[str] = Field(default_factory=list)
    columns: list[ParsedColumnSummary] = Field(default_factory=list)
    relationships: list[ReadRelationship] = Field(default_factory=list)
    safe_value_hints: list[SafeValueHint] = Field(default_factory=list)
    message: Optional[str] = None
    error_code: Optional[str] = None

    def to_tool_content(self) -> str:
        if not self.ok:
            return (
                f'{{"ok": false, "error_code": "{self.error_code}", '
                f'"message": {self.message!r}, "table": {self.table!r}}}'
            )
        if self.typed:
            return self.model_dump_json(exclude={"create_ddl"})
        return self.model_dump_json()


# ── Phase 2: evidence notebook ───────────────────────────────────────────────

ObservationKind = Literal["search", "read", "index"]
HypothesisKind = Literal["table_role", "join", "filter", "metric", "grain"]
HypothesisStatus = Literal["untrusted", "promoted", "rejected"]
RelationshipStatus = Literal["validated", "rejected", "untrusted"]
Confidence = Literal["high", "medium", "low"]
SlotCoverageStatus = Literal["needed", "n/a", "filled", "uncovered"]


class Observation(BaseModel):
    evidence_id: str
    kind: ObservationKind
    table: Optional[str] = None
    column: Optional[str] = None
    payload_digest: str
    snapshot_id: str


class ObservedColumn(BaseModel):
    name: str
    data_type: str
    nullable: bool = True
    comment: Optional[str] = None


class ObservedTable(BaseModel):
    table: str
    create_ddl: str
    evidence_id: str
    primary_key: list[str] = Field(default_factory=list)
    columns: list[ObservedColumn] = Field(default_factory=list)
    display_name: Optional[str] = None
    relationships: list[ReadRelationship] = Field(default_factory=list)
    safe_value_hints: list[SafeValueHint] = Field(default_factory=list)
    lifecycle: str = "production"


class DanglingKeyFact(BaseModel):
    table: str
    column: str
    stem: str
    data_type: str
    evidence_id: str


class Hypothesis(BaseModel):
    claim: str
    kind: HypothesisKind
    confidence_by_model: Confidence = "medium"
    evidence_ids: list[str] = Field(default_factory=list)
    status: HypothesisStatus = "untrusted"
    left_table: Optional[str] = None
    left_column: Optional[str] = None
    right_table: Optional[str] = None
    right_column: Optional[str] = None


class RelationshipCandidate(BaseModel):
    left_table: str
    left_column: str
    right_table: str
    right_column: str
    authority: RelationshipAuthority
    confidence: Confidence
    status: RelationshipStatus
    reasons: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    discriminator: Optional[str] = None
    constraint: Optional[str] = None
    pairs: list[list[str]] = Field(default_factory=list)

    @property
    def is_composite(self) -> bool:
        return len(self.pairs) > 1

    @property
    def edge_key(self) -> str:
        if self.is_composite and self.constraint:
            return f"{self.left_table} -> {self.right_table}#{self.constraint}"
        return (
            f"{self.left_table}.{self.left_column}"
            f" -> {self.right_table}.{self.right_column}"
        )


def format_relationship_join(edge: RelationshipCandidate) -> str:
    """Human-readable join condition for one relationship edge."""
    if edge.is_composite:
        return " AND ".join(
            f"{edge.left_table}.{left} = {edge.right_table}.{right}"
            for left, right in edge.pairs
        )
    return f"{edge.left_table}.{edge.left_column} = {edge.right_table}.{edge.right_column}"


def format_relationship_edge_label(edge: RelationshipCandidate) -> str:
    """Compact edge label for scratchpad and SQL pack listings."""
    if edge.is_composite:
        pair_text = " AND ".join(f"{left}->{right}" for left, right in edge.pairs)
        return f"{edge.left_table} -> {edge.right_table} ({pair_text})"
    return (
        f"{edge.left_table}.{edge.left_column} -> "
        f"{edge.right_table}.{edge.right_column}"
    )


class RejectedPath(BaseModel):
    reason: str
    edge_keys: list[str] = Field(default_factory=list)


class SlotCoverageEntry(BaseModel):
    slot_type: str
    value: str
    status: SlotCoverageStatus
    reason: Optional[str] = None


class EvidenceNotebook(BaseModel):
    snapshot_id: str
    observations: list[Observation] = Field(default_factory=list)
    observed_catalog: dict[str, ObservedTable] = Field(default_factory=dict)
    seen_tables: list[str] = Field(default_factory=list)
    seen_columns: list[str] = Field(default_factory=list)
    dangling_keys: list[DanglingKeyFact] = Field(default_factory=list)
    hypotheses: list[Hypothesis] = Field(default_factory=list)
    relationships: list[RelationshipCandidate] = Field(default_factory=list)
    rejected_paths: list[RejectedPath] = Field(default_factory=list)
    notebook_text: str = ""


class MergeResult(BaseModel):
    notebook: EvidenceNotebook
    information_gain: int = 0
    streak_eligible: bool = False
    slot_coverage: list[SlotCoverageEntry] = Field(default_factory=list)


# ── Phase 3: explorer loop ───────────────────────────────────────────────────

ExplorerPhase = Literal["DISCOVER", "TRACE"]
ExplorerOutcome = Literal[
    "ready_for_sql",
    "clarify",
    "schema_insufficient",
    "budget_exhausted",
    "error",
]
JoinExecutionPolicy = Literal["notebook", "eval_lexical", "strict"]
AggregationFunction = Literal["SUM", "COUNT", "AVG", "MIN", "MAX", "NONE"]


class GroundedSchemaEvidence(BaseModel):
    fact_table: str
    metric_column: str = ""
    aggregation_function: AggregationFunction = "SUM"
    join_path: list[str] = Field(default_factory=list)
    dimension_columns: list[str] = Field(default_factory=list)
    filters_observed: list[str] = Field(default_factory=list)
    evidence_reasoning: str = ""
    source: Literal["explorer", "derived"] = "derived"


class ExplorerBudgets(BaseModel):
    max_model_calls: int = 20
    max_search_calls: int = 40
    max_read_calls: int = 25
    max_observed_tables: int = 15
    discover_force_trace_after: int = 8
    zero_gain_stop_streak: int = 3
    recursion_limit: int = 70
    bootstrap_search_count: int = 0


class ClarificationAsk(BaseModel):
    question: str
    reason: Optional[str] = None


class DecisionRecord(BaseModel):
    """Structured deliberation from record_decision (C5)."""

    highest_gap: str
    thinking_summary: str
    rejected_paths: list[str] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    hypotheses: list[str] = Field(default_factory=list)


class ExplorerStats(BaseModel):
    model_calls: int = 0
    search_calls: int = 0
    read_calls: int = 0
    gain_events: int = 0
    zero_gain_streak_max: int = 0
    duration_ms: int = 0
    phase_switches: int = 0
    trace_model_calls: int = 0
    bootstrap_search_count: int = 0


CatalogSource = Literal["metakb", "live_fallback", "ddl"]


class ExplorerRequest(BaseModel):
    question: str
    search_terms: list[str] = Field(default_factory=list)
    slots: list[dict] = Field(default_factory=list)
    snapshot_id: str
    effective_tables: list[str]
    dialect: str = "mysql"
    company_code: str
    connection_id: int
    user_id: Optional[int] = None
    join_execution_policy: JoinExecutionPolicy = "notebook"
    budgets: ExplorerBudgets = Field(default_factory=ExplorerBudgets)
    structured_intent: Optional[dict] = None
    required_reads: list[str] = Field(default_factory=list)
    catalog_source: CatalogSource = "ddl"
    metakb_catalog_id: Optional[int] = None
    metakb_generation: Optional[int] = None


class ExplorerResult(BaseModel):
    outcome: ExplorerOutcome
    snapshot_id: str
    observations: list[Observation] = Field(default_factory=list)
    observed_catalog: dict[str, ObservedTable] = Field(default_factory=dict)
    hypotheses: list[Hypothesis] = Field(default_factory=list)
    relationships: list[RelationshipCandidate] = Field(default_factory=list)
    canonical_path: list[RelationshipCandidate] = Field(default_factory=list)
    rejected_paths: list[RejectedPath] = Field(default_factory=list)
    uncovered_hard_slots: list[str] = Field(default_factory=list)
    clarification: Optional[ClarificationAsk] = None
    fingerprints: list[str] = Field(default_factory=list)
    stats: ExplorerStats = Field(default_factory=ExplorerStats)
    decision_summaries: list[str] = Field(default_factory=list)
    notebook_text: str = ""
    dangling_keys: list[DanglingKeyFact] = Field(default_factory=list)
    search_terms: list[str] = Field(default_factory=list)
    unread_candidates: list[str] = Field(default_factory=list)
    error_message: Optional[str] = None
    grounded_evidence: Optional[GroundedSchemaEvidence] = None
