"""
Pydantic output models for all KB pipeline agents (1–11).

Used with LangChain's with_structured_output() to enforce typed LLM responses.
Each agent has an ItemModel (one record) and an OutputModel (wrapper with .items list).

Category A — array output (agents 2C, 3C, 4, 5, 6, 7, 8, 9, 10, 11)
Category B — dict with dynamic keys (agents 1C batch, 1C PK inference, 3D enrichment)

Field names match exactly what each agent's _normalize_*() and _bind_*() functions
expect via .get() — verified against each normalizer before writing.
"""
from __future__ import annotations

from typing import Dict, List, Optional

from pydantic import BaseModel, Field, field_validator


# ---------------------------------------------------------------------------
# Agent 2C — Column semantic enrichment
# ---------------------------------------------------------------------------

class ColumnEmbedding(BaseModel):
    column_index: int
    embedding_text: str = ""


class ColumnEmbeddingBatch(BaseModel):
    results: List[ColumnEmbedding] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Agent 3C — Relationship inference
# ---------------------------------------------------------------------------

class RelationItem(BaseModel):
    left_table: str = ""
    left_column: str = ""
    right_table: str = ""
    right_column: str = ""
    confidence: float = 0.5
    reason: str = ""


class RelationsOutput(BaseModel):
    items: List[RelationItem] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Agent 3D — Relationship embedding text enrichment
# List-based schema avoids Dict[str,str] → additionalProperties, which
# OpenAI function calling handles unreliably (intermittent empty returns).
# ---------------------------------------------------------------------------

class RelationExplanationItem(BaseModel):
    """
    Represents a single relationship explanation from LLM.
    
    CRITICAL: index MUST be 1-indexed (starts from 1, not 0) to match prompt numbering.
    The prompt explicitly numbers relationships starting from 1.
    """
    index: int = Field(..., ge=1, le=1000, description="1-indexed position in chunk (must be >= 1)")
    explanation: str = Field(default="", min_length=0, description="Business explanation for the relationship")
    
    @field_validator("explanation", mode="before")
    @classmethod
    def strip_explanation(cls, v: object) -> str:
        """Strip whitespace and quotes from explanation text."""
        if isinstance(v, str):
            return v.strip().strip('"\'')
        return ""


class RelationExplanations(BaseModel):
    """
    Wrapper for batch relationship explanations from LLM.
    
    CRITICAL: All items must have valid 1-indexed indices matching the prompt.
    """
    explanations: List[RelationExplanationItem] = Field(
        default_factory=list,
        description="List of relationship explanations, one per relationship in chunk"
    )


# ---------------------------------------------------------------------------
# Agent 4 — Constraint extraction
# Fields match _bind_constraint() and _normalize_constraint() .get() calls.
# ---------------------------------------------------------------------------

class ConstraintItem(BaseModel):
    description: str = ""
    table: Optional[str] = None
    column: Optional[str] = None
    operator: str = "="
    values: List[str] = Field(default_factory=list)
    sql_fragment: Optional[str] = None
    business_impact: str = ""
    confidence: float = 0.5
    primary_entity: Optional[str] = None
    requires_join_table: Optional[str] = None
    requires_join_condition: Optional[str] = None
    is_mandatory: bool = False
    source_claim_ids: List[str] = Field(default_factory=list)


class ConstraintOutput(BaseModel):
    items: List[ConstraintItem] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Agent 5 — Metric extraction
# Fields match _bind_metric() and _normalize_metric() .get() calls.
# ---------------------------------------------------------------------------

class MetricItem(BaseModel):
    metric_name: str = ""
    description: str = ""
    table: Optional[str] = None
    column: Optional[str] = None
    aggregation: str = "CUSTOM"
    formula: Optional[str] = None
    null_handling: str = "COALESCE"
    business_context: str = ""
    conflict_flag: bool = False
    confidence: float = 0.5
    source_claim_ids: List[str] = Field(default_factory=list)


class MetricOutput(BaseModel):
    items: List[MetricItem] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Agent 6 — Derived logic extraction
# Fields match _normalize_derived_logic() .get() calls.
# ---------------------------------------------------------------------------

class DerivedLogicItem(BaseModel):
    logic_id: str = ""
    description: str = ""
    sql_case_when: Optional[str] = None
    affected_columns: List[str] = Field(default_factory=list)
    output_column: Optional[str] = None
    unresolved_references: List[str] = Field(default_factory=list)
    business_rationale: str = ""
    confidence: float = 0.5
    source_claim_ids: List[str] = Field(default_factory=list)


class DerivedLogicOutput(BaseModel):
    items: List[DerivedLogicItem] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Agent 7 — Business rule extraction
# Fields match _normalize_rule() .get() calls.
# ---------------------------------------------------------------------------

class BusinessRuleItem(BaseModel):
    rule_id: str = ""
    rule_type: str = "other"
    description: str = ""
    sql_hint: Optional[str] = None
    affected_tables: List[str] = Field(default_factory=list)
    affected_columns: List[str] = Field(default_factory=list)
    enforcement_mechanism: str = ""
    business_impact: str = ""
    confidence: float = 0.5
    source_claim_ids: List[str] = Field(default_factory=list)


class BusinessRulesOutput(BaseModel):
    items: List[BusinessRuleItem] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Agent 8 — Role mapping
# Fields match _validate_and_score() and _normalize_role_mapping() .get() calls.
# ---------------------------------------------------------------------------

class RoleMappingItem(BaseModel):
    role_name: str = ""
    description: str = ""
    table: Optional[str] = None
    column: Optional[str] = None
    match_type: str = "semantic"
    organizational_context: str = ""
    responsibilities: str = ""
    confidence: float = 0.5
    source_claim_ids: List[str] = Field(default_factory=list)


class RoleMappingsOutput(BaseModel):
    items: List[RoleMappingItem] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Agent 9 — Process flow extraction
# Nested FlowStage mirrors the stage dict shape _normalize_stages() expects.
# ---------------------------------------------------------------------------

class FlowStage(BaseModel):
    order: int = 0
    name: str = ""
    description: str = ""
    is_terminal: bool = False
    column_hint: Optional[str] = None

    @field_validator("order", mode="before")
    @classmethod
    def coerce_order(cls, v: object) -> int:
        try:
            return int(v)
        except (TypeError, ValueError):
            return 0


class FlowItem(BaseModel):
    flow_name: str = ""
    description: str = ""
    stages: List[FlowStage] = Field(default_factory=list)
    terminal_states: List[str] = Field(default_factory=list)
    primary_table: Optional[str] = None
    status_column: Optional[str] = None
    business_context: str = ""
    confidence: float = 0.5
    source_claim_ids: List[str] = Field(default_factory=list)


class FlowsOutput(BaseModel):
    items: List[FlowItem] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Agent 10 — KPI composition
# Fields match _normalize_kpi() .get() calls.
# ---------------------------------------------------------------------------

class KPIItem(BaseModel):
    kpi_name: str = ""
    description: str = ""
    formula: Optional[str] = None
    dependencies: List[str] = Field(default_factory=list)
    table_context: str = "unknown"
    entity_grain: str = ""
    default_filters: List[Dict[str, str]] = Field(default_factory=list)
    exclusions: List[Dict[str, str]] = Field(default_factory=list)
    filters_defined: bool = False
    exclusions_defined: bool = False
    time_basis: str = ""
    duplicate_handling: str = ""
    business_impact: str = ""
    unresolved_columns: List[str] = Field(default_factory=list)
    confidence: float = 0.5
    source_claim_ids: List[str] = Field(default_factory=list)


class KPIsOutput(BaseModel):
    items: List[KPIItem] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Agent 1C — Table description enrichment batches (Category B)
# Prompt instructs LLM to place data under "descriptions" key.
# ---------------------------------------------------------------------------

class TableDescriptions(BaseModel):
    descriptions: Dict[str, str] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Agent 1C — Primary key inference (Category B)
# Prompt instructs LLM to place data under "inferred_pks" key.
# ---------------------------------------------------------------------------

class PKInference(BaseModel):
    inferred_pks: Dict[str, List[str]] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Shared — LLM-generated embedding text batch (utils/embedding_text.py)
# texts[i] corresponds to input record i in the batch prompt.
# Used by enrich_records_with_llm_embedding_text() across agents 4-11.
# ---------------------------------------------------------------------------

class EmbeddingTextBatch(BaseModel):
    texts: List[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Agent 12 — LLM semantic validation result
# ---------------------------------------------------------------------------

class Agent12ValidationResult(BaseModel):
    overall_status: str = "PASS"
    issues: List[str] = Field(default_factory=list)
    confidence: str = "HIGH"


# ---------------------------------------------------------------------------
# Agent 0 — SOP capability flags (LLM-as-judge binary output)
# ---------------------------------------------------------------------------

class SOPFlags(BaseModel):
    """Binary capability detection output for one SOP chunk."""
    metrics:        bool = False
    constraints:    bool = False
    derived_logic:  bool = False
    role_mapping:   bool = False
    flows:          bool = False
    business_rules: bool = False
    kpis:           bool = False
