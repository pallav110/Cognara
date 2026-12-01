"""Join-graph search helpers for Phase 3 candidate discovery."""

from __future__ import annotations

from jev_nlsql.types import JoinEdge


def _edge_key(edge: JoinEdge) -> tuple[str, tuple[str, ...], str, tuple[str, ...]]:
    return (
        edge.left_table,
        edge.left_columns,
        edge.right_table,
        edge.right_columns,
    )


def _other_endpoint(edge: JoinEdge, table_name: str) -> str:
    if edge.left_table == table_name:
        return edge.right_table
    return edge.left_table


def direct_edges_between(
    table_a: str,
    table_b: str,
    adj: dict[str, list[JoinEdge]],
) -> list[JoinEdge]:
    """Return stored edges connecting two tables (parallel edges stay separate)."""
    if table_a == table_b:
        return []
    results: list[JoinEdge] = []
    for edge in adj.get(table_a, []):
        if _other_endpoint(edge, table_a) == table_b:
            results.append(edge)
    return results


def bridge_paths_depth_two(
    table_a: str,
    table_b: str,
    adj: dict[str, list[JoinEdge]],
    *,
    allowed_tables: set[str],
) -> list[tuple[str, JoinEdge, JoinEdge]]:
    """Find one-hop bridge paths between two grounded tables."""
    if table_a == table_b:
        return []

    paths: list[tuple[str, JoinEdge, JoinEdge]] = []
    seen_paths: set[tuple[str, str, str, str, str, str]] = set()

    for edge_a in adj.get(table_a, []):
        bridge = _other_endpoint(edge_a, table_a)
        if bridge == table_b or bridge not in allowed_tables:
            continue
        for edge_b in adj.get(bridge, []):
            if _other_endpoint(edge_b, bridge) != table_b:
                continue
            path_key = (
                table_a,
                edge_a.left_table,
                edge_a.left_columns[0],
                bridge,
                edge_b.left_table,
                edge_b.left_columns[0],
            )
            if path_key in seen_paths:
                continue
            seen_paths.add(path_key)
            paths.append((bridge, edge_a, edge_b))

    return paths


def collect_join_candidates(
    grounded_tables: list[str],
    adj: dict[str, list[JoinEdge]],
    *,
    catalog_tables: set[str],
) -> tuple[list[JoinEdge], set[str]]:
    """Collect direct grounded edges plus depth-2 bridge edges."""
    table_set = set(grounded_tables)
    allowed_tables = set(catalog_tables) | table_set

    candidates: list[JoinEdge] = []
    bridge_tables: set[str] = set()
    seen_edges: set[tuple[str, tuple[str, ...], str, tuple[str, ...]]] = set()

    def add_edge(edge: JoinEdge) -> None:
        key = _edge_key(edge)
        if key in seen_edges:
            return
        seen_edges.add(key)
        candidates.append(edge)

    for table_name in grounded_tables:
        for edge in adj.get(table_name, []):
            if edge.left_table in table_set and edge.right_table in table_set:
                add_edge(edge)

    for index, table_a in enumerate(grounded_tables):
        for table_b in grounded_tables[index + 1 :]:
            if direct_edges_between(table_a, table_b, adj):
                continue
            for bridge, edge_a, edge_b in bridge_paths_depth_two(
                table_a,
                table_b,
                adj,
                allowed_tables=allowed_tables,
            ):
                bridge_tables.add(bridge)
                add_edge(edge_a)
                add_edge(edge_b)

    return candidates, bridge_tables


def _is_self_edge(edge: JoinEdge) -> bool:
    return edge.left_table == edge.right_table


def _cross_table_neighbors(
    candidates: list[JoinEdge],
    grounded_tables: list[str],
) -> dict[str, set[str]]:
    grounded_set = set(grounded_tables)
    neighbors: dict[str, set[str]] = {table: set() for table in grounded_set}
    for edge in candidates:
        if _is_self_edge(edge):
            continue
        if edge.left_table in grounded_set and edge.right_table in grounded_set:
            neighbors[edge.left_table].add(edge.right_table)
            neighbors[edge.right_table].add(edge.left_table)
    return neighbors


def order_join_candidates(
    candidates: list[JoinEdge],
    grounded_tables: list[str],
) -> tuple[list[JoinEdge], list[JoinEdge]]:
    """Split candidates into primary and deferred self-edges.

    Non-connecting self-edges (table already has a cross-table candidate) are
    deferred so they do not compete with connecting edges during Jev scoring.
    """
    grounded_set = set(grounded_tables)
    if len(grounded_set) <= 1:
        return candidates, []

    cross_neighbors = _cross_table_neighbors(candidates, grounded_tables)
    primary: list[JoinEdge] = []
    deferred: list[JoinEdge] = []

    for edge in candidates:
        if not _is_self_edge(edge):
            primary.append(edge)
            continue
        table = edge.left_table
        if table in cross_neighbors and cross_neighbors[table]:
            deferred.append(edge)
        else:
            primary.append(edge)

    return primary, deferred


def filter_redundant_self_edges(
    deferred: list[JoinEdge],
    selected: list[JoinEdge],
) -> list[JoinEdge]:
    """Drop self-edges whose FK column is already used by a selected cross-table edge.

    e.g. selected ``oim_jobs.sales_rep_fk = contacts.contact_id`` makes
    ``contacts.sales_rep_fk = contacts.contact_id`` redundant (same role column),
    while a different hierarchy column (``team_leader_fk``) is kept.
    """
    kept: list[JoinEdge] = []
    for edge in deferred:
        table = edge.left_table
        fk_cols = {col.lower() for col in edge.left_columns}
        used: set[str] = set()
        for sel in selected:
            if _is_self_edge(sel):
                continue
            if sel.left_table != table:
                used.update(col.lower() for col in sel.left_columns)
            if sel.right_table != table:
                used.update(col.lower() for col in sel.right_columns)
        if fk_cols & used:
            continue
        kept.append(edge)
    return kept


def are_tables_connected(edges: list[JoinEdge], tables: list[str]) -> bool:
    """Return True when grounded tables form one connected component."""
    table_set = set(tables)
    if len(table_set) <= 1:
        return True

    parent = {table: table for table in table_set}

    def find(node: str) -> str:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def union(left: str, right: str) -> None:
        root_left = find(left)
        root_right = find(right)
        if root_left != root_right:
            parent[root_right] = root_left

    for edge in edges:
        if _is_self_edge(edge):
            continue
        if edge.left_table in table_set and edge.right_table in table_set:
            union(edge.left_table, edge.right_table)

    roots = {find(table) for table in table_set}
    return len(roots) == 1


def _connected_components(
    tables: set[str],
    edges: list[JoinEdge],
) -> list[set[str]]:
    parent = {table: table for table in tables}

    def find(node: str) -> str:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def union(left: str, right: str) -> None:
        root_left = find(left)
        root_right = find(right)
        if root_left != root_right:
            parent[root_right] = root_left

    for edge in edges:
        if _is_self_edge(edge):
            continue
        if edge.left_table in tables and edge.right_table in tables:
            union(edge.left_table, edge.right_table)

    components: dict[str, set[str]] = {}
    for table in tables:
        root = find(table)
        components.setdefault(root, set()).add(table)
    return list(components.values())


def tables_touched_by_cross_table_edges(edges: list[JoinEdge]) -> set[str]:
    """Return tables referenced by selected cross-table edges only."""
    tables: set[str] = set()
    for edge in edges:
        if _is_self_edge(edge):
            continue
        tables.add(edge.left_table)
        tables.add(edge.right_table)
    return tables


def repair_selected_edges(
    selected: list[JoinEdge],
    ranked: list[tuple[JoinEdge, float]],
    tables_touched: set[str],
) -> list[JoinEdge]:
    """Add bridging edges when selected cross-table edges leave tables disconnected."""
    if len(tables_touched) <= 1:
        return list(selected)

    selected_keys = {_edge_key(edge) for edge in selected}
    repaired = list(selected)
    cross_selected = [edge for edge in repaired if not _is_self_edge(edge)]

    while True:
        components = _connected_components(tables_touched, cross_selected)
        if len(components) <= 1:
            break

        bridge_edge: JoinEdge | None = None
        for edge, _score in ranked:
            if _edge_key(edge) in selected_keys:
                continue
            if _is_self_edge(edge):
                continue
            left_component = next(
                (index for index, component in enumerate(components) if edge.left_table in component),
                None,
            )
            right_component = next(
                (index for index, component in enumerate(components) if edge.right_table in component),
                None,
            )
            if (
                left_component is not None
                and right_component is not None
                and left_component != right_component
            ):
                bridge_edge = edge
                break

        if bridge_edge is None:
            break

        repaired.append(bridge_edge)
        selected_keys.add(_edge_key(bridge_edge))
        cross_selected.append(bridge_edge)

    return repaired
