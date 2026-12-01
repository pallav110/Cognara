"""Enumerate competing fact-table + metric-column grains from explorer evidence."""

from __future__ import annotations

import re
from collections import defaultdict, deque
from typing import Any, Optional

from pydantic import BaseModel, Field

from simple_nlsql.schema_explorer.completeness import (
    _aggregation_needs_summable_measure,
    _entity_tokens,
    _is_metric_column,
    _is_summable_measure_column,
    _table_matches_entity_token,
)
from simple_nlsql.schema_explorer.contracts import (
    ExplorerResult,
    ObservedTable,
    RelationshipCandidate,
)
from simple_nlsql.schema_explorer.merge import table_has_polymorphic_pair
from simple_nlsql.schema_explorer.measure_intent import (
    column_intent_match_score,
    intent_dimension_tables,
)
from simple_nlsql.schema_explorer.path_selection import _SCORE_THRESHOLD, score_edge

_DENORMALIZED_COLUMN_RE = re.compile(r"^(rank|ttm_|cached_|precomputed_)", re.IGNORECASE)
_REVENUE_WORDS = frozenset(
    {"revenue", "sales", "money", "billing", "invoice", "invoiced", "amount", "total"}
)
_UNITS_WORDS = frozenset({"sold", "units", "quantity", "qty", "shipped", "ordered"})

MAX_CANDIDATE_GRAINS = 12


class CandidateGrain(BaseModel):
    grain_id: str
    fact_table: str
    metric_column: str
    dimension_table: str = ""
    join_edges: list[RelationshipCandidate] = Field(default_factory=list)
    score: int = 0
    notes: str = ""


def _notebook_from_result(result: ExplorerResult):
    """Minimal adapter so path helpers can reuse EvidenceNotebook-shaped inputs."""
    from simple_nlsql.schema_explorer.contracts import EvidenceNotebook

    return EvidenceNotebook(
        snapshot_id=result.snapshot_id,
        observed_catalog=result.observed_catalog,
        relationships=result.relationships,
        rejected_paths=result.rejected_paths,
    )


def _build_adjacency(
    edges: list[tuple[RelationshipCandidate, int]],
) -> dict[str, list[tuple[str, RelationshipCandidate, int]]]:
    adjacency: dict[str, list[tuple[str, RelationshipCandidate, int]]] = defaultdict(list)
    for edge, edge_score in edges:
        adjacency[edge.left_table].append((edge.right_table, edge, edge_score))
        adjacency[edge.right_table].append((edge.left_table, edge, edge_score))
    return adjacency


def _shortest_path_between(
    adjacency: dict[str, list[tuple[str, RelationshipCandidate, int]]],
    start: str,
    end: str,
) -> list[RelationshipCandidate] | None:
    if start == end:
        return []

    queue: deque[tuple[str, list[RelationshipCandidate]]] = deque([(start, [])])
    visited_depth: dict[str, int] = {start: 0}
    shortest_len: int | None = None
    best_paths: list[list[RelationshipCandidate]] = []

    while queue:
        node, path_edges = queue.popleft()
        depth = len(path_edges)
        if shortest_len is not None and depth > shortest_len:
            break

        for neighbor, edge, _edge_score in adjacency.get(node, []):
            next_depth = depth + 1
            if shortest_len is not None and next_depth > shortest_len:
                continue

            next_path = path_edges + [edge]
            if neighbor == end:
                if shortest_len is None:
                    shortest_len = next_depth
                if next_depth == shortest_len:
                    best_paths.append(next_path)
                continue

            prior = visited_depth.get(neighbor)
            if prior is not None and prior < next_depth:
                continue
            if prior is None or prior == next_depth:
                visited_depth[neighbor] = next_depth
                queue.append((neighbor, next_path))

    if not best_paths or len(best_paths) > 1:
        return None
    return best_paths[0]


def _dimension_tables(
    catalog: dict[str, ObservedTable],
    entity_tokens: list[str],
) -> list[str]:
    matches: list[str] = []
    for table_name in catalog:
        if any(_table_matches_entity_token(table_name, token) for token in entity_tokens):
            matches.append(table_name)
    return sorted(matches)


def _is_line_table(table_name: str) -> bool:
    lowered = table_name.lower()
    return any(
        token in lowered
        for token in ("_items", "_lines", "_details", "_entries", "_line")
    )


def _is_header_table(table_name: str) -> bool:
    return not _is_line_table(table_name)


def _question_prefers_line_grain(question: str, structured_intent: Optional[dict[str, Any]]) -> bool:
    lowered = question.lower()
    if any(word in lowered for word in _UNITS_WORDS):
        return True
    if structured_intent:
        metric = str(structured_intent.get("metric") or "").lower()
        if any(word in metric for word in _UNITS_WORDS):
            return True
    return False


def _question_prefers_header_grain(question: str, structured_intent: Optional[dict[str, Any]]) -> bool:
    lowered = question.lower()
    if any(word in lowered for word in _REVENUE_WORDS):
        return True
    if structured_intent:
        metric = str(structured_intent.get("metric") or "").lower()
        if any(word in metric for word in _REVENUE_WORDS):
            return True
    return False


def _column_deprecated(table: ObservedTable, column_name: str) -> bool:
    for col in table.columns:
        if col.name == column_name:
            comment = (col.comment or "").lower()
            return "deprecated" in comment
    return False


def _score_grain(
    *,
    fact_table: str,
    metric_column: str,
    dimension_table: str,
    join_edges: list[RelationshipCandidate],
    table: ObservedTable,
    question: str,
    structured_intent: Optional[dict[str, Any]],
    notebook,
) -> tuple[int, str]:
    score = 50
    notes: list[str] = ["metric column on read table"]

    if dimension_table and join_edges:
        score += 20
        notes.append(f"suffix join to {dimension_table}")
    elif dimension_table:
        score += 5
        notes.append(f"dimension candidate {dimension_table}")

    if join_edges:
        edge_score = sum(score_edge(edge, notebook) for edge in join_edges)
        score += min(edge_score // max(len(join_edges), 1), 30)
        if any(edge.discriminator for edge in join_edges):
            score += 8
            notes.append("typed polymorphic join")

    column_names = [col.name for col in table.columns]
    if table_has_polymorphic_pair(column_names):
        score -= 25
        notes.append("polymorphic table penalized")

    if _column_deprecated(table, metric_column):
        score -= 15
        notes.append("deprecated join/metric penalized")

    if _DENORMALIZED_COLUMN_RE.match(metric_column):
        score -= 20
        notes.append("cached/pre-aggregated column penalized")

    prefers_line = _question_prefers_line_grain(question, structured_intent)
    prefers_header = _question_prefers_header_grain(question, structured_intent)
    if prefers_line and _is_line_table(fact_table):
        score += 10
    elif prefers_line and _is_header_table(fact_table):
        score -= 5
    if prefers_header and _is_header_table(fact_table):
        score += 10
    elif prefers_header and _is_line_table(fact_table):
        score -= 5

    intent_boost = column_intent_match_score(
        column_name=metric_column,
        table_name=fact_table,
        structured_intent=structured_intent,
        question=question,
    )
    if intent_boost:
        score += intent_boost
        notes.append(f"intent match {intent_boost:+d}")

    return score, "; ".join(notes)


def _attach_dimension(
    fact_table: str,
    catalog: dict[str, ObservedTable],
    dimension_tables: list[str],
    adjacency: dict[str, list[tuple[str, RelationshipCandidate, int]]],
    *,
    structured_intent: Optional[dict[str, Any]] = None,
) -> tuple[str, list[RelationshipCandidate]]:
    preferred = intent_dimension_tables(dimension_tables, structured_intent)
    search_order = preferred + [
        table_name for table_name in dimension_tables if table_name not in preferred
    ]

    best_dimension = ""
    best_path: list[RelationshipCandidate] = []
    best_path_len: int | None = None
    best_is_preferred = False

    for dimension in search_order:
        if dimension == fact_table:
            continue
        path = _shortest_path_between(adjacency, fact_table, dimension)
        if path is None:
            continue
        path_len = len(path)
        is_preferred = dimension in preferred
        if is_preferred and not best_is_preferred:
            best_dimension, best_path, best_path_len, best_is_preferred = (
                dimension,
                path,
                path_len,
                True,
            )
            continue
        if is_preferred and best_is_preferred and best_path_len is not None:
            if path_len < best_path_len:
                best_dimension, best_path, best_path_len = dimension, path, path_len
            continue
        if not best_is_preferred and not is_preferred:
            if best_path_len is None or path_len < best_path_len:
                best_dimension, best_path, best_path_len = dimension, path, path_len

    return best_dimension, best_path


def filter_grains_excluding_tried(
    grains: list[CandidateGrain],
    tried_grains: list[dict],
) -> list[CandidateGrain]:
    """Drop already-tried (fact_table, metric_column) pairs and reassign grain ids."""
    tried_measures = {
        (str(entry.get("fact_table") or ""), str(entry.get("metric_column") or ""))
        for entry in tried_grains
        if isinstance(entry, dict) and entry.get("fact_table")
    }
    filtered = [
        grain
        for grain in grains
        if (grain.fact_table, grain.metric_column) not in tried_measures
    ]
    for index, grain in enumerate(filtered):
        grain.grain_id = f"g{index}"
    return filtered


def enumerate_candidate_grains(
    result: ExplorerResult,
    *,
    structured_intent: Optional[dict[str, Any]] = None,
    question: str = "",
) -> list[CandidateGrain]:
    """Return ranked (fact_table, metric_column) hypotheses from the read catalog."""
    catalog = dict(result.observed_catalog or {})
    if not catalog:
        return []

    notebook = _notebook_from_result(result)
    entity_tokens = _entity_tokens(question, structured_intent)
    dimension_tables = _dimension_tables(catalog, entity_tokens)

    scored_edges: list[tuple[RelationshipCandidate, int]] = []
    for edge in result.relationships:
        edge_score = score_edge(edge, notebook)
        if edge_score >= _SCORE_THRESHOLD:
            scored_edges.append((edge, edge_score))
    adjacency = _build_adjacency(scored_edges)

    summable_intent = _aggregation_needs_summable_measure(question, structured_intent)
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for table_name, table in catalog.items():
        for col in table.columns:
            if summable_intent:
                if not _is_summable_measure_column(col.name, col.data_type):
                    continue
            elif not _is_metric_column(col.name, col.data_type):
                continue
            key = (table_name, col.name)
            if key in seen:
                continue
            seen.add(key)
            pairs.append(key)

    if not pairs:
        fallback_table = sorted(catalog.keys())[0]
        return [
            CandidateGrain(
                grain_id="g0",
                fact_table=fallback_table,
                metric_column="",
                notes="no metric column on read tables",
            )
        ]

    grains: list[CandidateGrain] = []
    for fact_table, metric_column in pairs:
        table = catalog[fact_table]
        dimension_table, join_edges = _attach_dimension(
            fact_table,
            catalog,
            dimension_tables,
            adjacency,
            structured_intent=structured_intent,
        )
        score, notes = _score_grain(
            fact_table=fact_table,
            metric_column=metric_column,
            dimension_table=dimension_table,
            join_edges=join_edges,
            table=table,
            question=question,
            structured_intent=structured_intent,
            notebook=notebook,
        )
        grains.append(
            CandidateGrain(
                grain_id="",
                fact_table=fact_table,
                metric_column=metric_column,
                dimension_table=dimension_table,
                join_edges=join_edges,
                score=score,
                notes=notes,
            )
        )

    grains.sort(key=lambda grain: (-grain.score, grain.fact_table, grain.metric_column))
    grains = grains[:MAX_CANDIDATE_GRAINS]
    for index, grain in enumerate(grains):
        grain.grain_id = f"g{index}"
    return grains
