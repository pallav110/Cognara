"""Query-time schema commitment library.

Provides types, slots, candidates, tagging, coverage solving, SchemaCatalog
slices, JoinCatalog proofs, and compatibility projections. The supervisor
grounding node uses these APIs as the Phase 6b production membership path.
"""
from nlsql.commitment.candidates import (
    build_candidates,
    is_hard_precommit,
)
from nlsql.commitment.catalog import (
    build_query_schema_catalog,
    introspect_slice,
)
from nlsql.commitment.join_catalog import (
    JoinCatalog,
    build_join_catalog,
    edges_from_governed_graph,
    load_governed_graph,
)
from nlsql.commitment.project import (
    build_compatibility_projections,
    build_p2_grounded,
    project_column_context,
    project_grounded_tables,
    project_join_conditions,
    project_ranked_grounded_tables,
    project_rrf_score_breakdown,
)
from nlsql.commitment.slots import (
    SlotBuildResult,
    build_plan_constraints,
    build_requirement_slots,
    parse_filter_column,
)
from nlsql.commitment.solver import (
    JoinIndex,
    SolveResult,
    grow_named_tables,
    solve_commitments,
)
from nlsql.commitment.tagging import cover_strength, is_count_metric, tag_candidates
from nlsql.commitment.types import (
    CatalogColumn,
    CatalogIdentity,
    CatalogTable,
    ColumnHit,
    ColumnSpec,
    ForeignKeySpec,
    JoinEdge,
    JoinPredicate,
    JoinProof,
    JoinProofSet,
    PromotionEvent,
    QuerySchemaCatalog,
    RequirementSlot,
    SchemaCandidate,
    SchemaCommitment,
    TypeFamily,
    canon_ident,
    stable_short_hash,
)

__all__ = [
    "CatalogColumn",
    "CatalogIdentity",
    "CatalogTable",
    "ColumnHit",
    "ColumnSpec",
    "ForeignKeySpec",
    "JoinCatalog",
    "JoinEdge",
    "JoinIndex",
    "JoinPredicate",
    "JoinProof",
    "JoinProofSet",
    "PromotionEvent",
    "QuerySchemaCatalog",
    "RequirementSlot",
    "SchemaCandidate",
    "SchemaCommitment",
    "SolveResult",
    "SlotBuildResult",
    "TypeFamily",
    "build_candidates",
    "build_compatibility_projections",
    "build_join_catalog",
    "build_p2_grounded",
    "build_plan_constraints",
    "build_query_schema_catalog",
    "build_requirement_slots",
    "canon_ident",
    "cover_strength",
    "grow_named_tables",
    "is_count_metric",
    "edges_from_governed_graph",
    "introspect_slice",
    "is_hard_precommit",
    "load_governed_graph",
    "parse_filter_column",
    "project_column_context",
    "project_grounded_tables",
    "project_join_conditions",
    "project_ranked_grounded_tables",
    "project_rrf_score_breakdown",
    "stable_short_hash",
    "solve_commitments",
    "tag_candidates",
]
