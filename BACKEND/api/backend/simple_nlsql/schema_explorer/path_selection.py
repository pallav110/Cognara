"""Canonical join path selection from validated relationship edges (P3Q-3)."""

from __future__ import annotations

from collections import defaultdict, deque

from simple_nlsql.schema_explorer.completeness import (
    _entity_tokens,
    _is_metric_column,
    _metric_required,
    _table_matches_entity_token,
)
from simple_nlsql.schema_explorer.contracts import (
    EvidenceNotebook,
    ObservedTable,
    RelationshipCandidate,
)

_SCORE_THRESHOLD = 0

_AUTHORITY_WEIGHT = {
    "declared_fk": 40,
    "suffix_pk_type": 30,
    "role_comment": 25,
    "shared_business_key": 20,
    "model_hypothesis": 5,
}

def score_edge(edge: RelationshipCandidate, notebook: EvidenceNotebook) -> int:
    """Higher is better. Schema-agnostic heuristics only."""
    if edge.status == "validated":
        score = 100
    elif edge.status == "untrusted":
        score = 10
    else:
        return -1

    score += _AUTHORITY_WEIGHT.get(edge.authority, 0)

    if edge.left_column.endswith(("_fk", "_id")):
        score += 15
    if "sales_reps" in edge.right_table or edge.right_table.endswith("_map"):
        score -= 20

    return score


def _table_has_metric_columns(table: ObservedTable) -> bool:
    return any(_is_metric_column(col.name, col.data_type) for col in table.columns)


def _component_has_trace_edge(
    component: list[str],
    trace_edges: list[RelationshipCandidate],
) -> bool:
    component_set = set(component)
    return any(
        edge.left_table in component_set and edge.right_table in component_set
        for edge in trace_edges
    )


def _connected_components(
    read_tables: list[str],
    trace_edges: list[RelationshipCandidate],
) -> list[list[str]]:
    read_set = set(read_tables)
    adjacency: dict[str, set[str]] = defaultdict(set)
    for edge in trace_edges:
        if edge.left_table in read_set and edge.right_table in read_set:
            adjacency[edge.left_table].add(edge.right_table)
            adjacency[edge.right_table].add(edge.left_table)

    visited: set[str] = set()
    components: list[list[str]] = []
    for table in read_tables:
        if table in visited:
            continue
        stack = [table]
        component: list[str] = []
        while stack:
            node = stack.pop()
            if node in visited:
                continue
            visited.add(node)
            component.append(node)
            stack.extend(adjacency.get(node, []))
        components.append(sorted(component))
    return components


def _score_component(
    component: list[str],
    notebook: EvidenceNotebook,
    entity_tokens: list[str],
    trace_edges: list[RelationshipCandidate],
) -> int:
    score = len(component)
    if not _component_has_trace_edge(component, trace_edges):
        score -= 50
    for table_name in component:
        table = notebook.observed_catalog.get(table_name)
        if table is None:
            continue
        if any(_table_matches_entity_token(table_name, token) for token in entity_tokens):
            score += 10
        if _table_has_metric_columns(table):
            score += 3
    return score


def _anchors_within_component(
    component: list[str],
    notebook: EvidenceNotebook,
    *,
    entity_tokens: list[str],
    metric_needed: bool,
    trace_edges: list[RelationshipCandidate],
) -> list[str]:
    if len(component) <= 1:
        return list(component)

    entity_anchors = [
        table_name
        for table_name in component
        if any(_table_matches_entity_token(table_name, token) for token in entity_tokens)
    ]
    anchors = list(dict.fromkeys(entity_anchors))

    if metric_needed:
        metric_candidates = [
            table_name
            for table_name in component
            if table_name not in anchors
            and _table_has_metric_columns(notebook.observed_catalog[table_name])
        ]
        if metric_candidates and len(anchors) < 2:
            anchors.append(metric_candidates[0])
        elif not anchors and metric_candidates:
            anchors.append(metric_candidates[0])

    if len(anchors) >= 2:
        return anchors

    component_set = set(component)
    for edge in trace_edges:
        if edge.left_table in component_set and edge.right_table in component_set:
            return list(dict.fromkeys([edge.left_table, edge.right_table]))

    if len(component) >= 2:
        return component[:2]
    return anchors


def _anchor_tables(
    notebook: EvidenceNotebook,
    *,
    anchor_tables: list[str] | None,
    structured_intent: dict | None,
    question: str = "",
) -> list[str]:
    if anchor_tables:
        return list(dict.fromkeys(anchor_tables))

    read_tables = list(notebook.observed_catalog.keys())
    if len(read_tables) <= 1:
        return read_tables

    trace_edges = [
        edge for edge in notebook.relationships if edge.status in {"validated", "untrusted"}
    ]
    components = _connected_components(read_tables, trace_edges)
    entity_tokens = _entity_tokens(question, structured_intent)
    metric_needed = _metric_required(question, structured_intent)

    if len(components) == 1 and len(components[0]) <= 1:
        return read_tables

    best_component = max(
        components,
        key=lambda component: _score_component(
            component,
            notebook,
            entity_tokens,
            trace_edges,
        ),
    )
    return _anchors_within_component(
        best_component,
        notebook,
        entity_tokens=entity_tokens,
        metric_needed=metric_needed,
        trace_edges=trace_edges,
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
) -> tuple[list[RelationshipCandidate] | None, bool]:
    """Return (path_edges, is_ambiguous). Path is None when unreachable."""
    if start == end:
        return [], False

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

    if not best_paths:
        return None, False
    if len(best_paths) > 1:
        return None, True
    return best_paths[0], False


def _merge_path_edges(paths: list[list[RelationshipCandidate]]) -> list[RelationshipCandidate]:
    merged: dict[str, RelationshipCandidate] = {}
    for path in paths:
        for edge in path:
            merged[edge.edge_key] = edge
    return list(merged.values())


def select_canonical_path(
    notebook: EvidenceNotebook,
    *,
    anchor_tables: list[str] | None = None,
    structured_intent: dict | None = None,
    question: str = "",
) -> list[RelationshipCandidate]:
    """Return ordered edges for one join path, or [] if single-table or ambiguous."""
    anchors = _anchor_tables(
        notebook,
        anchor_tables=anchor_tables,
        structured_intent=structured_intent,
        question=question,
    )
    if len(anchors) <= 1:
        return []

    if any("ambiguous_parent" in path.reason for path in notebook.rejected_paths):
        return []

    scored_edges: list[tuple[RelationshipCandidate, int]] = []
    for edge in notebook.relationships:
        edge_score = score_edge(edge, notebook)
        if edge_score >= _SCORE_THRESHOLD:
            scored_edges.append((edge, edge_score))

    if not scored_edges:
        return []

    adjacency = _build_adjacency(scored_edges)
    primary = anchors[0]
    collected_paths: list[list[RelationshipCandidate]] = []

    for target in anchors[1:]:
        path, ambiguous = _shortest_path_between(adjacency, primary, target)
        if ambiguous:
            return []
        if path is None:
            return []
        collected_paths.append(path)

    merged = _merge_path_edges(collected_paths)
    if not merged:
        return []

    ordered: list[RelationshipCandidate] = []
    seen_tables = {primary}
    remaining = {edge.edge_key: edge for edge in merged}
    while remaining:
        progressed = False
        for key, edge in list(remaining.items()):
            if edge.left_table in seen_tables:
                ordered.append(edge)
                seen_tables.add(edge.right_table)
                remaining.pop(key)
                progressed = True
            elif edge.right_table in seen_tables:
                ordered.append(edge)
                seen_tables.add(edge.left_table)
                remaining.pop(key)
                progressed = True
        if not progressed:
            ordered.extend(remaining.values())
            break

    return ordered
