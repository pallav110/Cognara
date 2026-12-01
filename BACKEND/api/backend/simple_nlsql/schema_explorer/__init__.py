"""Schema explorer core for the simple_nlsql experiment."""

from simple_nlsql.schema_explorer.completeness import can_proceed_to_sql, compute_slot_coverage
from simple_nlsql.schema_explorer.contracts import (
    ClarificationAsk,
    DanglingKeyFact,
    EvidenceNotebook,
    ExplorerBudgets,
    ExplorerRequest,
    ExplorerResult,
    ExplorerStats,
    GroundedSchemaEvidence,
    Hypothesis,
    MergeResult,
    Observation,
    ObservedTable,
    ReadResponse,
    RelationshipCandidate,
    SearchHit,
    SearchResponse,
)
from simple_nlsql.schema_explorer.graph import run_explorer
from simple_nlsql.schema_explorer.merge import MergeState, merge_tool_result, new_merge_state
from simple_nlsql.schema_explorer.middleware.merge import apply_merge_after_tool
from simple_nlsql.schema_explorer.relationships import validate_all_relationships, validate_merge_state
from simple_nlsql.schema_explorer.tools import ExplorerToolContext, read_schema, search_schema

__all__ = [
    "ClarificationAsk",
    "DanglingKeyFact",
    "EvidenceNotebook",
    "ExplorerBudgets",
    "ExplorerRequest",
    "ExplorerResult",
    "ExplorerStats",
    "GroundedSchemaEvidence",
    "ExplorerToolContext",
    "Hypothesis",
    "MergeResult",
    "MergeState",
    "Observation",
    "ObservedTable",
    "ReadResponse",
    "RelationshipCandidate",
    "SearchHit",
    "SearchResponse",
    "apply_merge_after_tool",
    "can_proceed_to_sql",
    "compute_slot_coverage",
    "merge_tool_result",
    "new_merge_state",
    "read_schema",
    "run_explorer",
    "search_schema",
    "validate_all_relationships",
    "validate_merge_state",
]
