"""Pure compatibility projections for schema commitment artifacts.

This module is Phase 6a only: it translates commitments, the catalog slice,
and join proofs into the state shapes used by the current supervisor. It does
not wire or change grounding-node membership.
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from nlsql.commitment.types import (
    CatalogColumn,
    JoinProofSet,
    QuerySchemaCatalog,
    SchemaCandidate,
    SchemaCommitment,
)

_HARD_ORIGINS = frozenset({
    "table_hint",
    "glossary",
    "query_token",
    "metric_definition",
})


def project_grounded_tables(
    commitments: Sequence[SchemaCommitment],
) -> list[str]:
    """Return canonical committed table names in commitment order."""
    return _unique_tables(commitment.table for commitment in commitments)


def project_ranked_grounded_tables(
    commitments: Sequence[SchemaCommitment],
    candidates: Sequence[SchemaCandidate],
) -> list[str]:
    """Return only committed tables, ordered by candidate try-order.

    A validated hard precommit may have no retrieval candidate. Such tables
    have no try-order score, so they retain commitment order after scored
    candidates.
    """
    committed = project_grounded_tables(commitments)
    canonical_by_key = {_table_key(table): table for table in committed}
    ranked: list[str] = []
    seen: set[str] = set()

    for candidate in sorted(candidates, key=_try_order_key):
        key = _table_key(candidate.table)
        if key not in canonical_by_key or key in seen:
            continue
        ranked.append(canonical_by_key[key])
        seen.add(key)

    ranked.extend(table for table in committed if _table_key(table) not in seen)
    return ranked


def project_column_context(
    catalog: QuerySchemaCatalog | None,
    commitments: Sequence[SchemaCommitment] | None = None,
    candidates: Sequence[SchemaCandidate] | None = None,
) -> dict[str, list[str]]:
    """Project name-only column context from the catalog or candidate hits.

    Live catalog names win when present. When introspection timed out or the
    catalog slice was never built, fall back to candidate ``column_hits``.
    """
    if commitments is not None:
        tables = project_grounded_tables(commitments)
    elif catalog is not None:
        tables = list(catalog.committed_tables)
    else:
        tables = []
    hits_by_key = {
        _table_key(candidate.table): candidate
        for candidate in (candidates or [])
        if candidate.table
    }
    context: dict[str, list[str]] = {}
    for table_name in tables:
        if catalog is not None:
            table = catalog.get_table(table_name)
            if table is not None:
                context[table.name] = [
                    column.name for column in table.columns.values()
                ]
                continue
        candidate = hits_by_key.get(_table_key(table_name))
        if candidate is None or not candidate.column_hits:
            continue
        context[candidate.table] = list(dict.fromkeys(
            hit.column for hit in candidate.column_hits if hit.column
        ))
    return context


def project_join_conditions(join_proofs: JoinProofSet | None) -> list[dict[str, str]]:
    """Flatten proof predicates into the legacy, intentionally lossy shape."""
    if join_proofs is None:
        return []
    conditions: list[dict[str, str]] = []
    for proof in join_proofs.proofs:
        for predicate in proof.predicates:
            conditions.append({
                "from_table": predicate.left_table,
                "from_col": predicate.left_column,
                "to_table": predicate.right_table,
                "to_col": predicate.right_column,
            })
    return conditions


def project_rrf_score_breakdown(
    candidates: Sequence[SchemaCandidate],
    commitments: Sequence[SchemaCommitment],
) -> list[dict[str, Any]]:
    """Build the existing flat RRF trace with commitment-aware membership."""
    commitment_by_key = {
        _table_key(commitment.table): commitment for commitment in commitments
    }
    rows: list[dict[str, Any]] = []

    for rank, candidate in enumerate(sorted(candidates, key=_try_order_key), start=1):
        scores = candidate.qdrant_scores
        hint_scores = [
            score
            for arm, score in scores.items()
            if arm.startswith("col_hint:") or arm.startswith("schema_exact")
        ]
        commitment = commitment_by_key.get(_table_key(candidate.table))
        schema_exact = any(
            arm == "schema_exact" or arm.startswith("schema_exact:")
            for arm in [*candidate.arm_hits, *scores.keys()]
        )
        rows.append({
            "rank": rank,
            "table": candidate.table,
            "in_final_grounded": commitment is not None,
            "rrf_score": round(candidate.rrf_score, 6),
            "likelihood": (
                round(candidate.likelihood, 6)
                if candidate.likelihood is not None
                else None
            ),
            "arms_hit": sorted(candidate.arm_hits),
            "n_arms": len(set(candidate.arm_hits)),
            "qdrant_table_phrase": round(scores.get("table_phrase", 0.0), 6),
            "qdrant_col_phrase": round(scores.get("column_phrase", 0.0), 6),
            "qdrant_col_hints": round(max(hint_scores, default=0.0), 6),
            "is_hard_hint": bool(
                (commitment is not None and commitment.hard)
                or set(candidate.origins) & _HARD_ORIGINS
            ),
            "is_top2_phrase": (
                candidate.phrase_rank is not None and candidate.phrase_rank <= 2
            ),
            "is_schema_exact": schema_exact,
            "demotion_reason": candidate.demotion_reason,
        })
    return rows


def build_compatibility_projections(
    commitments: Sequence[SchemaCommitment],
    candidates: Sequence[SchemaCandidate],
    catalog: QuerySchemaCatalog | None,
    join_proofs: JoinProofSet | None,
) -> dict[str, Any]:
    """Build state-compatible grounding outputs from coverage artifacts.

    Join proofs are optional. A coverage set is projected even when the live
    catalog slice is missing and the join is still unproved.
    """
    return {
        "grounded_tables": project_grounded_tables(commitments),
        "ranked_grounded_tables": project_ranked_grounded_tables(
            commitments,
            candidates,
        ),
        "column_context": project_column_context(
            catalog,
            commitments,
            candidates,
        ),
        "join_conditions": project_join_conditions(join_proofs),
        "rrf_score_breakdown": project_rrf_score_breakdown(
            candidates,
            commitments,
        ),
    }


def build_p2_grounded(
    commitments: Sequence[SchemaCommitment],
    catalog: QuerySchemaCatalog,
    join_proofs: JoinProofSet,
) -> dict[str, Any]:
    """Build the typed Phase-3 transfer payload from catalog and proofs."""
    committed_tables = project_grounded_tables(commitments)
    columns: dict[str, list[dict[str, Any]]] = {}
    for table_name in committed_tables:
        table = catalog.get_table(table_name)
        if table is None:
            continue
        columns[table.name] = [
            _project_typed_column(column)
            for column in table.columns.values()
        ]

    join_paths = [
        {
            "join_type": proof.join_type,
            "from_table": proof.left_table,
            "to_table": proof.right_table,
            "condition": proof.join_sql,
            "authority": proof.authority,
            "companion_predicates": list(proof.companion_predicates),
        }
        for proof in join_proofs.proofs
    ]

    return {
        "tables": committed_tables,
        "schema": catalog.render_ddl(committed_tables),
        "columns": columns,
        "join_paths": join_paths,
        "join_proofs": join_proofs.model_dump(),
        "schema_version": catalog.identity.schema_version,
        "graph_version": catalog.identity.graph_version,
    }


def _project_typed_column(column: CatalogColumn) -> dict[str, Any]:
    """Keep current prompt aliases while retaining catalog type metadata."""
    return {
        "table": column.table,
        "name": column.name,
        "type": column.data_type,
        "data_type": column.data_type,
        "type_family": column.type_family,
        "nullable": column.nullable,
        "is_primary_key": column.is_primary_key,
        "is_unique": column.is_unique,
        "is_sensitive": column.is_sensitive,
        "comment": column.comment,
        "role": column.role,
        "aggregation": column.aggregation,
        "semantic_label": column.semantic_label,
        "description": (
            column.description
            or column.semantic_label
            or column.comment
        ),
        "currency_like": column.currency_like,
        "fingerprint": column.fingerprint if isinstance(column.fingerprint, dict) else None,
        "distinct_count": column.distinct_count,
        "numeric_range": column.numeric_range,
        "numeric_avg": column.numeric_avg,
        "sample_values": column.sample_values,
    }


def _try_order_key(candidate: SchemaCandidate) -> tuple[float, float, str]:
    return (
        -candidate.rrf_score,
        -(candidate.likelihood or 0.0),
        candidate.table.lower(),
    )


def _unique_tables(tables: Iterable[str]) -> list[str]:
    unique: list[str] = []
    seen: set[str] = set()
    for raw_table in tables:
        table = str(raw_table or "").strip()
        key = _table_key(table)
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append(table)
    return unique


def _table_key(table: str) -> str:
    return (table or "").strip().lower()


__all__ = [
    "build_compatibility_projections",
    "build_p2_grounded",
    "project_column_context",
    "project_grounded_tables",
    "project_join_conditions",
    "project_ranked_grounded_tables",
    "project_rrf_score_breakdown",
]
