"""Map explorer evidence into the governed NL-SQL commitment contracts.

The explorer expands recall only. It never creates commitments, join proofs,
or SQL. The active grounding node must re-run its deterministic tagger, solver,
live catalog builder, and join proof after applying this map.
"""

from __future__ import annotations

from typing import Any

from nlsql.commitment.types import ColumnHit, SchemaCandidate
from simple_nlsql.schema_explorer.contracts import ExplorerResult


_EXECUTABLE_RUNTIME_AUTHORITIES = frozenset({"declared_fk", "shared_business_key"})


def _canonical_table(name: str, allowed: dict[str, str]) -> str | None:
    return allowed.get(str(name or "").strip().lower())


def _column_role(name: str, data_type: str) -> str:
    lowered = str(name or "").lower()
    dtype = str(data_type or "").lower()
    if any(token in dtype for token in ("date", "time", "timestamp")):
        return "temporal"
    if any(token in lowered for token in ("amount", "total", "revenue", "price", "cost", "qty", "quantity")):
        return "metric"
    if lowered.endswith(("_id", "_fk")) or lowered == "id":
        return "identifier"
    return "dimension"


def _candidate_from_observation(table_name: str, observed: Any) -> SchemaCandidate:
    primary_key = list(getattr(observed, "primary_key", None) or [])
    column_hits = []
    for column in getattr(observed, "columns", None) or []:
        column_name = str(getattr(column, "name", "") or "")
        if not column_name:
            continue
        data_type = str(getattr(column, "data_type", "") or "")
        column_hits.append(ColumnHit(
            column=column_name,
            role=_column_role(column_name, data_type),
            datatype=data_type,
            is_primary=column_name in primary_key,
            is_foreign=column_name.lower().endswith(("_id", "_fk")),
            semantic_label=str(getattr(column, "comment", "") or ""),
        ))
    return SchemaCandidate(
        table=table_name,
        origins=["schema_explorer"],
        primary_key=primary_key,
        has_time_columns=any(hit.role == "temporal" for hit in column_hits),
        has_status_column=any(
            hit.column.lower() in {"status", "state", "active", "is_active"}
            for hit in column_hits
        ),
        column_hits=column_hits,
    )


def _runtime_edges(result: ExplorerResult, allowed: dict[str, str]) -> list[dict[str, Any]]:
    edges: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str]] = set()
    for relationship in result.relationships:
        if relationship.status != "validated":
            continue
        if relationship.authority not in _EXECUTABLE_RUNTIME_AUTHORITIES:
            continue
        left_table = _canonical_table(relationship.left_table, allowed)
        right_table = _canonical_table(relationship.right_table, allowed)
        if not left_table or not right_table:
            continue
        key = (
            left_table.lower(), relationship.left_column.lower(),
            right_table.lower(), relationship.right_column.lower(),
        )
        if key in seen:
            continue
        seen.add(key)
        edges.append({
            "edge_id": f"schema_explorer:{relationship.edge_key}",
            "left_table": left_table,
            "left_columns": [relationship.left_column],
            "right_table": right_table,
            "right_columns": [relationship.right_column],
            "join_type": "INNER",
            "edge_type": "RUNTIME_INFERRED",
            "authority": relationship.authority,
            "evidence_ids": list(relationship.evidence_ids),
            "reasons": list(relationship.reasons),
        })
    return edges


def map_explorer_result_hybrid(
    result: ExplorerResult,
    *,
    effective_tables: list[str],
) -> dict:
    """Return recall candidates and tightly validated runtime edge candidates."""
    allowed = {
        str(table).strip().lower(): str(table).strip()
        for table in effective_tables
        if str(table).strip()
    }
    candidates: list[SchemaCandidate] = []
    for raw_table, observed in result.observed_catalog.items():
        canonical = _canonical_table(raw_table, allowed)
        if canonical is None:
            continue
        candidates.append(_candidate_from_observation(canonical, observed))
    return {
        "candidates": candidates,
        "runtime_edges": _runtime_edges(result, allowed),
        "trace": {
            "outcome": result.outcome,
            "snapshot_id": result.snapshot_id,
            "observed_tables": [candidate.table for candidate in candidates],
            "uncovered_hard_slots": list(result.uncovered_hard_slots),
            "rejected_paths": [item.model_dump() for item in result.rejected_paths],
            "stats": result.stats.model_dump(),
            "error_message": result.error_message,
        },
    }
