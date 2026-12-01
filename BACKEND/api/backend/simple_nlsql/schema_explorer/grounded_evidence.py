"""GroundedSchemaEvidence: explorer emission, validation, and derived fallback."""

from __future__ import annotations

import re
from typing import Literal, Optional

from simple_nlsql.schema_explorer.candidate_grains import CandidateGrain, enumerate_candidate_grains
from simple_nlsql.schema_explorer.contracts import (
    format_relationship_join,
    AggregationFunction,
    ExplorerResult,
    GroundedSchemaEvidence,
    RelationshipCandidate,
)
from simple_nlsql.schema_explorer.merge import MergeState

AggregationFunctionType = Literal["SUM", "COUNT", "AVG", "MIN", "MAX", "NONE"]

_COUNT_RE = re.compile(r"\b(?:how many|count|number of)\b", re.IGNORECASE)
_AVG_RE = re.compile(r"\b(?:average|avg|mean)\b", re.IGNORECASE)
_MIN_RE = re.compile(r"\b(?:minimum|min)\b", re.IGNORECASE)
_MAX_RE = re.compile(r"\b(?:maximum|max)\b", re.IGNORECASE)
_JOIN_TABLE_RE = re.compile(
    r"([`\"]?[A-Za-z_][A-Za-z0-9_]*[`\"]?)\s*\.\s*[`\"]?[A-Za-z_][A-Za-z0-9_]*[`\"]?"
)
_VALID_AGGREGATIONS = frozenset({"SUM", "COUNT", "AVG", "MIN", "MAX", "NONE"})


def format_join_path(edges: list[RelationshipCandidate]) -> list[str]:
    """Serialize relationship edges as human-readable join conditions."""
    return [format_relationship_join(edge) for edge in edges]


def infer_aggregation_function(
    question: str,
    structured_intent: Optional[dict] = None,
) -> AggregationFunction:
    if structured_intent:
        for slot in structured_intent.get("slots") or []:
            if not isinstance(slot, dict):
                continue
            agg = str(slot.get("aggregation") or slot.get("agg") or "").upper()
            if agg in _VALID_AGGREGATIONS:
                return agg  # type: ignore[return-value]

    if _COUNT_RE.search(question):
        return "COUNT"
    if _AVG_RE.search(question):
        return "AVG"
    if _MIN_RE.search(question):
        return "MIN"
    if _MAX_RE.search(question):
        return "MAX"
    return "SUM"


def _tables_referenced_in_join_path(join_path: list[str]) -> set[str]:
    tables: set[str] = set()
    for clause in join_path:
        for match in _JOIN_TABLE_RE.finditer(clause):
            tables.add(match.group(1).strip("`\" "))
    return tables


def _normalize_aggregation(value: str) -> AggregationFunction | None:
    agg = str(value or "").strip().upper()
    if agg in _VALID_AGGREGATIONS:
        return agg  # type: ignore[return-value]
    return None


def validate_emit_grounded_evidence(
    merge_state: MergeState,
    *,
    fact_table: str,
    metric_column: str,
    aggregation_function: str,
    join_path: list[str],
    dimension_columns: list[str] | None = None,
    filters_observed: list[str] | None = None,
    evidence_reasoning: str,
) -> tuple[GroundedSchemaEvidence | None, str | None]:
    """Validate explorer-emitted evidence against the read catalog."""
    table_name = str(fact_table or "").strip()
    if not table_name:
        return None, "fact_table is required"
    if table_name not in merge_state.observed_catalog:
        return None, f"fact_table {table_name!r} is not in the read catalog"

    agg = _normalize_aggregation(aggregation_function)
    if agg is None:
        return None, f"invalid aggregation_function {aggregation_function!r}"

    metric = str(metric_column or "").strip()
    if agg != "COUNT" and not metric:
        return None, "metric_column is required unless aggregation_function is COUNT"

    catalog = merge_state.observed_catalog
    if metric and metric not in {col.name for col in catalog[table_name].columns}:
        return None, f"metric_column {metric!r} not found on read table {table_name}"

    for dim in dimension_columns or []:
        dim_col = str(dim or "").strip()
        if not dim_col:
            continue
        if "." in dim_col:
            dim_table, dim_name = dim_col.split(".", 1)
            if dim_table not in catalog:
                return None, f"dimension column references unread table {dim_table!r}"
            if dim_name not in {col.name for col in catalog[dim_table].columns}:
                return None, f"dimension column {dim_col!r} not found in read catalog"
        else:
            found = any(
                dim_col in {col.name for col in table.columns}
                for table in catalog.values()
            )
            if not found:
                return None, f"dimension column {dim_col!r} not found in read catalog"

    join_tables = _tables_referenced_in_join_path(join_path)
    unread_join_tables = join_tables - set(catalog.keys())
    if unread_join_tables:
        preview = ", ".join(sorted(unread_join_tables))
        return None, f"join_path references unread table(s): {preview}"

    reasoning = str(evidence_reasoning or "").strip()
    if not reasoning:
        return None, "evidence_reasoning is required — summarize trace & gap from read CREATE blocks"

    return (
        GroundedSchemaEvidence(
            fact_table=table_name,
            metric_column=metric,
            aggregation_function=agg,
            join_path=[str(path).strip() for path in join_path if str(path).strip()],
            dimension_columns=[str(col).strip() for col in (dimension_columns or []) if str(col).strip()],
            filters_observed=[
                str(item).strip() for item in (filters_observed or []) if str(item).strip()
            ],
            evidence_reasoning=reasoning,
            source="explorer",
        ),
        None,
    )


def store_grounded_evidence(
    merge_state: MergeState,
    evidence: GroundedSchemaEvidence,
) -> None:
    merge_state.grounded_evidence = evidence


def _join_edges_for_grain(
    grain: CandidateGrain,
    result: ExplorerResult,
) -> list[RelationshipCandidate]:
    if grain.join_edges:
        return list(grain.join_edges)
    if result.canonical_path:
        return list(result.canonical_path)
    return []


def _dimension_columns_from_intent(structured_intent: Optional[dict]) -> list[str]:
    if not structured_intent:
        return []
    columns: list[str] = []
    for slot in structured_intent.get("slots") or []:
        if not isinstance(slot, dict):
            continue
        slot_type = str(slot.get("type") or slot.get("slot_type") or "").lower()
        if slot_type not in {"dimension", "entity", "group_by", "group"}:
            continue
        value = str(slot.get("column") or slot.get("value") or slot.get("name") or "").strip()
        if value and value not in columns:
            columns.append(value)
    return columns


def grounded_evidence_from_grain(
    grain: CandidateGrain,
    result: ExplorerResult,
    *,
    question: str,
    structured_intent: Optional[dict] = None,
) -> GroundedSchemaEvidence:
    join_edges = _join_edges_for_grain(grain, result)
    reasoning_parts = [part for part in (grain.notes, *result.decision_summaries[:2]) if part]
    return GroundedSchemaEvidence(
        fact_table=grain.fact_table,
        metric_column=grain.metric_column,
        aggregation_function=infer_aggregation_function(question, structured_intent),
        join_path=format_join_path(join_edges),
        dimension_columns=_dimension_columns_from_intent(structured_intent),
        filters_observed=[],
        evidence_reasoning="; ".join(reasoning_parts)
        or f"Derived fallback grain: {grain.fact_table}.{grain.metric_column or '*'}",
        source="derived",
    )


def derive_grounded_evidence(
    result: ExplorerResult,
    *,
    question: str,
    structured_intent: Optional[dict] = None,
    merge_state: MergeState | None = None,
) -> GroundedSchemaEvidence | None:
    """Prefer explorer-emitted evidence; derive only as fallback."""
    if merge_state is not None and merge_state.grounded_evidence is not None:
        return merge_state.grounded_evidence
    if result.grounded_evidence is not None and result.grounded_evidence.source == "explorer":
        return result.grounded_evidence
    if result.outcome != "ready_for_sql" or not result.observed_catalog:
        return None

    grains = enumerate_candidate_grains(
        result,
        structured_intent=structured_intent,
        question=question,
    )
    if not grains:
        return None

    return grounded_evidence_from_grain(
        grains[0],
        result,
        question=question,
        structured_intent=structured_intent,
    )


def candidate_grain_from_evidence(evidence: GroundedSchemaEvidence) -> CandidateGrain:
    return CandidateGrain(
        grain_id="g0",
        fact_table=evidence.fact_table,
        metric_column=evidence.metric_column,
        notes=evidence.evidence_reasoning,
    )


def primary_candidate_grains(
    result: ExplorerResult,
    *,
    question: str,
    structured_intent: Optional[dict] = None,
) -> list[CandidateGrain]:
    """Rank candidate grains with explorer grounded evidence first."""
    evidence = result.grounded_evidence
    if evidence is not None:
        primary = candidate_grain_from_evidence(evidence)
        enumerated = enumerate_candidate_grains(
            result,
            structured_intent=structured_intent,
            question=question,
        )
        for grain in enumerated:
            if grain.fact_table == evidence.fact_table and grain.metric_column == evidence.metric_column:
                primary.dimension_table = grain.dimension_table
                primary.join_edges = list(grain.join_edges)
                primary.score = grain.score
                break
        else:
            primary.join_edges = list(result.canonical_path)

        rest = [
            grain
            for grain in enumerated
            if (grain.fact_table, grain.metric_column) != (evidence.fact_table, evidence.metric_column)
        ]
        grains = [primary, *rest]
        for index, grain in enumerate(grains):
            grain.grain_id = f"g{index}"
        return grains

    return enumerate_candidate_grains(
        result,
        structured_intent=structured_intent,
        question=question,
    )
