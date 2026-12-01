"""Jev + Luna NL2SQL onboarding: catalog snapshot and join compiler."""

from jev_nlsql.catalog_adapter import build_catalog_snapshot, connection_dialect
from jev_nlsql.join_compiler import COMPILER_VERSION, JoinCompiler, compile_join_graph
from jev_nlsql.onboarding import (
    maybe_compile_jev_schema_snapshot,
    retry_failed_jev_schema_snapshot,
)
from jev_nlsql.pipeline import PipelineConfig, PipelineResult, run_pipeline, run_pipeline_for_tables
from jev_nlsql.subgraph import build_fallback_subgraph, get_fallback_subgraph
from jev_nlsql.store import (
    LoadedJevSnapshot,
    compute_catalog_fingerprint,
    filter_for_effective_tables,
    load_ready_snapshot,
    snapshot_needs_recompile,
    upsert_ready_snapshot,
)
from jev_nlsql.types import CatalogSnapshot, JoinEdge

__all__ = [
    "COMPILER_VERSION",
    "CatalogSnapshot",
    "JoinCompiler",
    "JoinEdge",
    "LoadedJevSnapshot",
    "PipelineConfig",
    "PipelineResult",
    "build_catalog_snapshot",
    "compile_join_graph",
    "compute_catalog_fingerprint",
    "connection_dialect",
    "build_fallback_subgraph",
    "filter_for_effective_tables",
    "get_fallback_subgraph",
    "maybe_compile_jev_schema_snapshot",
    "retry_failed_jev_schema_snapshot",
    "load_ready_snapshot",
    "run_pipeline",
    "run_pipeline_for_tables",
    "snapshot_needs_recompile",
    "upsert_ready_snapshot",
]
