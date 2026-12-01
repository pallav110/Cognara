"""
Graph-Based Join Path Planner
==============================
Given a set of grounded table names and a Knowledge Base join graph,
builds a weighted MultiGraph / MultiDiGraph and finds the minimum-cost
join sequence connecting all grounded tables.

Governed Graph Architecture:
  - MySQL KBKnowledgeRelationship (is_current = 1, approval_status = "approved", governance_state = "approved")
    and KBPipelineArtifact projection form the authoritative governed graph.
  - Governed graph loading NEVER queries Qdrant.
  - On path finding failure in a governed graph, returns status="no_safe_join_path"
    and planning_failed=True without falling back to Qdrant vectors.

Public API:
  GovernedGraph (dataclass)
  JoinPlan (dataclass)

  get_governed_graph(company_code, connection_id) -> GovernedGraph | None
  invalidate_graph_cache(company_code, connection_id, graph_version=None) -> None
  plan_governed_join_paths(governed_graph, grounded_tables) -> JoinPlan

  get_cached_graph(company_code, connection_id) -> nx.MultiGraph | nx.MultiDiGraph | None
  plan_join_paths(kb_joins, grounded_tables, G=None, is_governed=False)
    -> (planned_joins: list[KBJoinResult], intermediate_tables: list[str], planning_failed: bool)
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import networkx as nx
from sqlalchemy import select

from config.database import db_manager
from knowledge_base.governance.utils import safe_json_loads
from models import KBKnowledgeRelationship, KBPipelineArtifact
from nlsql.agent_core.kb_types import KBJoinResult

logger = logging.getLogger(__name__)

# Edge type → base weight (lower weight = higher preference in shortest-path selection)
_EDGE_TYPE_WEIGHT: dict[str, float] = {
    "fk":       0.05, "FK":       0.05,
    "inferred": 0.20, "INFERRED": 0.20,
    "semantic": 0.50, "SEMANTIC": 0.50,
}
_DEFAULT_WEIGHT = 0.20
_CACHE_TTL = 3600.0  # seconds

_governed_graph_cache: dict[tuple[str, int], tuple[GovernedGraph | None, float]] = {}
_legacy_graph_cache: dict[tuple[str, int], tuple[nx.MultiGraph | None, float]] = {}


def _join_weight(edge_type: str) -> float:
    return _EDGE_TYPE_WEIGHT.get(edge_type, _DEFAULT_WEIGHT)


@dataclass
class GovernedGraph:
    graph: nx.MultiDiGraph
    graph_version: str
    graph_checksum: str
    company_code: str
    connection_id: int


@dataclass
class JoinPlan:
    status: str  # "success" | "no_safe_join_path" | "no_governed_graph"
    planned_joins: List[KBJoinResult] = field(default_factory=list)
    intermediate_tables: List[str] = field(default_factory=list)
    graph_version: str = ""
    planning_failed: bool = False


# ---------------------------------------------------------------------------
# Governed DB Graph Loader
# ---------------------------------------------------------------------------

async def get_governed_graph(
    company_code: str,
    connection_id: int,
    graph_version: Optional[str] = None,
) -> GovernedGraph | None:
    """Load the authoritative governed join graph from MySQL.

    Reads approved, current KBKnowledgeRelationship rows and/or KBPipelineArtifact.
    Cached per (company_code, connection_id, graph_version) for up to 1 hour.
    Does NOT query Qdrant vectors.
    """
    key = (company_code, connection_id, graph_version or "latest")
    entry = _governed_graph_cache.get(key)
    if entry and (time.time() - entry[1]) < _CACHE_TTL:
        return entry[0]

    if db_manager.SessionLocal is None:
        logger.debug(
            "[graph_join_planner] DB not initialized — skipping governed graph load "
            "(company=%s, connection_id=%d)",
            company_code, connection_id,
        )
        return None

    try:
        async with db_manager.SessionLocal() as db:
            # 1. Query current approved relationship rows from MySQL
            stmt_rel = (
                select(KBKnowledgeRelationship)
                .where(
                    KBKnowledgeRelationship.company_code == company_code,
                    KBKnowledgeRelationship.connection_id == connection_id,
                    KBKnowledgeRelationship.is_current == 1,
                    KBKnowledgeRelationship.approval_status == "approved",
                    KBKnowledgeRelationship.governance_state == "approved",
                )
                .order_by(KBKnowledgeRelationship.record_key)
            )
            rel_res = await db.execute(stmt_rel)
            relationships = rel_res.scalars().all()

            # 2. Query artifact graph data for version/checksum metadata or fallback projection
            stmt_art = (
                select(KBPipelineArtifact)
                .where(
                    KBPipelineArtifact.company_code == company_code,
                    KBPipelineArtifact.connection_id == connection_id,
                    KBPipelineArtifact.graph_data.isnot(None),
                )
                .order_by(KBPipelineArtifact.updated_at.desc())
                .limit(1)
            )
            art_res = await db.execute(stmt_art)
            art = art_res.scalar_one_or_none()

        if not relationships and not art:
            _governed_graph_cache[key] = (None, time.time())
            return None

        art_data_str = art.graph_data if art else None
        G = _build_governed_multidigraph(relationships, art_graph_data=art_data_str)

        resolved_graph_version = art.graph_version if art and art.graph_version else ""
        graph_checksum = art.graph_checksum if art and art.graph_checksum else ""

        if not resolved_graph_version or not graph_checksum:
            edge_tuple_str = str(sorted([(u, v, k) for u, v, k in G.edges(keys=True)]))
            checksum_hex = hashlib.sha256(edge_tuple_str.encode("utf-8")).hexdigest()
            graph_checksum = graph_checksum or checksum_hex
            resolved_graph_version = resolved_graph_version or f"g_gov_{checksum_hex[:12]}"

        gov_graph = GovernedGraph(
            graph=G,
            graph_version=resolved_graph_version,
            graph_checksum=graph_checksum,
            company_code=company_code,
            connection_id=connection_id,
        )
        _governed_graph_cache[key] = (gov_graph, time.time())
        _governed_graph_cache[(company_code, connection_id, "latest")] = (gov_graph, time.time())
        logger.info(
            "[graph_join_planner] Loaded governed graph: %d nodes, %d edges "
            "(company=%s, connection_id=%d, version=%s)",
            G.number_of_nodes(), G.number_of_edges(), company_code, connection_id, resolved_graph_version,
        )
        return gov_graph

    except Exception as exc:
        logger.warning(
            "[graph_join_planner] Failed to load governed graph from DB (%r)", exc
        )
        return None


async def get_cached_graph(company_code: str, connection_id: int) -> nx.MultiGraph | nx.MultiDiGraph | None:
    """Legacy helper: returns the underlying NetworkX graph for a connection.

    Tries get_governed_graph first, returning its MultiDiGraph.
    If no governed graph exists, returns None.
    """
    gov_graph = await get_governed_graph(company_code, connection_id)
    if gov_graph is not None:
        return gov_graph.graph
    return None


def invalidate_graph_cache(
    company_code: str, connection_id: int, graph_version: Optional[str] = None
) -> None:
    """Evict the cached graph for a connection (call after KB promotion/re-run)."""
    keys_to_del = [
        k for k in list(_governed_graph_cache.keys())
        if isinstance(k, tuple) and len(k) >= 2 and k[0] == company_code and k[1] == connection_id
    ]
    for k in keys_to_del:
        _governed_graph_cache.pop(k, None)
    _legacy_graph_cache.pop((company_code, connection_id), None)


# ---------------------------------------------------------------------------
# Graph Construction
# ---------------------------------------------------------------------------

def _build_governed_multidigraph(
    relationships: list[KBKnowledgeRelationship],
    art_graph_data: str | None = None,
) -> nx.MultiDiGraph:
    """Build a directed nx.MultiDiGraph from approved KBKnowledgeRelationship rows or graph_data."""
    G = nx.MultiDiGraph()

    def _is_unsafe_m2m(rel_type: str, card_type: str, semantics: dict) -> bool:
        rt = (rel_type or "").lower()
        ct = (card_type or "").lower()
        st = str(semantics.get("cardinality") or semantics.get("relationship_type") or "").lower()
        if "many_to_many" in rt or "many_to_many" in ct or "many_to_many" in st or "m2m" in rt or "m2m" in ct:
            has_bridge = bool(
                semantics.get("bridge_table")
                or semantics.get("grain_strategy")
                or semantics.get("bridge_strategy")
                or semantics.get("has_bridge_table")
                or semantics.get("is_bridge_valid")
            )
            return not has_bridge
        return False

    def _filter_companion_predicates(preds: list) -> tuple[list, bool]:
        resolved = []
        has_unresolved_required = False
        for p in preds:
            if isinstance(p, dict):
                is_unresolved = p.get("is_unresolved") or p.get("status") == "unresolved" or p.get("unresolved")
                if is_unresolved:
                    if p.get("required"):
                        has_unresolved_required = True
                    continue
                resolved.append(p)
            elif isinstance(p, str) and p.strip():
                if "UNRESOLVED" in p or "unresolved" in p:
                    continue
                resolved.append(p)
        return resolved, has_unresolved_required

    if relationships:
        for rel in relationships:
            lt = (rel.left_table or "").strip()
            rt = (rel.right_table or "").strip()
            if not lt or not rt:
                continue

            lc = (rel.left_column or "").strip()
            rc = (rel.right_column or "").strip()
            join_sql = (rel.join_sql or "").strip()
            if not join_sql and (not lc or not rc):
                continue
            if not join_sql:
                join_sql = f"{lt}.{lc} = {rt}.{rc}"

            semantics = safe_json_loads(rel.relationship_semantics_json, default={}) or {}

            # Filter out forbidden risk flags
            risk_flags = semantics.get("risk_flags", [])
            if "forbidden" in risk_flags or semantics.get("is_forbidden"):
                continue

            rel_type = rel.relationship_type or ""
            card_ratio = rel.cardinality_ratio if hasattr(rel, "cardinality_ratio") else ""
            if _is_unsafe_m2m(rel_type, card_ratio or "", semantics):
                continue

            comp_preds, has_unresolved_req = _filter_companion_predicates(semantics.get("companion_predicates", []))
            if has_unresolved_req:
                continue

            key = rel.record_key or f"rel:{lt}_{lc}:{rt}_{rc}"
            cost = semantics.get("planning_cost") or (float(rel.confidence_score) if rel.confidence_score else 0.20)

            edge_attrs = {
                "record_key": key,
                "left_table": lt,
                "left_column": lc,
                "right_table": rt,
                "right_column": rc,
                "relationship_type": rel_type or "INFERRED",
                "join_sql": join_sql,
                "join_type": rel.join_type or "INNER",
                "relationship_semantics": semantics,
                "companion_predicates": comp_preds,
                "confidence": float(rel.confidence_score or 1.0),
                "cardinality_ratio": card_ratio or rel_type or rel.join_type or "FK/INNER",
                "weight": float(cost),
                "planning_cost": float(cost),
                "version": rel.version or 1,
                "origin": "governed_db",
                "flagged_for_review": False,
            }

            G.add_edge(lt, rt, key=key, **edge_attrs)

            inversion_val = False
            for inv_key in ("supports_inversion", "is_bidirectional", "allow_inversion", "bidirectional"):
                if inv_key in semantics:
                    inversion_val = bool(semantics[inv_key])
                    break

            if inversion_val:
                rev_key = f"{key}_rev"
                rev_attrs = dict(edge_attrs)
                rev_attrs["left_table"] = rt
                rev_attrs["left_column"] = rc
                rev_attrs["right_table"] = lt
                rev_attrs["right_column"] = lc
                rev_attrs["is_reverse"] = True
                G.add_edge(rt, lt, key=rev_key, **rev_attrs)

    elif art_graph_data:
        data = safe_json_loads(art_graph_data, default={}) or {}
        for edge in data.get("edges", []):
            lt = (edge.get("left_table") or "").strip()
            rt = (edge.get("right_table") or "").strip()
            if not lt or not rt:
                continue

            lc = (edge.get("left_column") or "").strip()
            rc = (edge.get("right_column") or "").strip()
            join_sql = (edge.get("join_sql") or "").strip()
            if not join_sql and (not lc or not rc):
                continue
            if not join_sql:
                join_sql = f"{lt}.{lc} = {rt}.{rc}"

            semantics = edge.get("relationship_semantics", {})
            risk_flags = semantics.get("risk_flags", [])
            if "forbidden" in risk_flags or semantics.get("is_forbidden"):
                continue

            rel_type = edge.get("relationship_type", "INFERRED")
            card_ratio = edge.get("cardinality_ratio", "")
            if _is_unsafe_m2m(rel_type, card_ratio, semantics):
                continue

            comp_preds, has_unresolved_req = _filter_companion_predicates(semantics.get("companion_predicates", []))
            if has_unresolved_req:
                continue

            key = edge.get("record_key") or f"edge_{lt}_{rt}"
            cost = edge.get("planning_cost", 0.20)

            edge_attrs = {
                "record_key": key,
                "left_table": lt,
                "left_column": lc,
                "right_table": rt,
                "right_column": rc,
                "relationship_type": rel_type,
                "join_sql": join_sql,
                "join_type": edge.get("join_type", "INNER"),
                "relationship_semantics": semantics,
                "companion_predicates": comp_preds,
                "confidence": 1.0,
                "cardinality_ratio": card_ratio or "FK/INNER",
                "weight": float(cost),
                "planning_cost": float(cost),
                "version": edge.get("version", 1),
                "origin": "governed_artifact",
                "flagged_for_review": False,
            }
            G.add_edge(lt, rt, key=key, **edge_attrs)

            inversion_val = False
            for inv_key in ("supports_inversion", "is_bidirectional", "allow_inversion", "bidirectional"):
                if inv_key in semantics:
                    inversion_val = bool(semantics[inv_key])
                    break

            if inversion_val:
                rev_key = f"{key}_rev"
                rev_attrs = dict(edge_attrs)
                rev_attrs["left_table"] = rt
                rev_attrs["left_column"] = rc
                rev_attrs["right_table"] = lt
                rev_attrs["right_column"] = lc
                rev_attrs["is_reverse"] = True
                G.add_edge(rt, lt, key=rev_key, **rev_attrs)

    return G


def build_nx_graph(kb_joins: list[KBJoinResult]) -> nx.MultiGraph:
    """Build a weighted undirected MultiGraph from a flat KBJoinResult list (legacy fallback)."""
    G: nx.MultiGraph = nx.MultiGraph()
    for j in kb_joins:
        lt = j.get("left_table", "")
        rt = j.get("right_table", "")
        if not lt or not rt:
            continue
        w = _join_weight(j.get("edge_type", ""))
        join_key = f"{lt}_{j.get('left_column', '')}_{rt}_{j.get('right_column', '')}"
        if not G.has_edge(lt, rt, key=join_key):
            G.add_edge(lt, rt, key=join_key, **_edge_attrs(j, w))
        else:
            existing_w = G[lt][rt][join_key].get("weight", float("inf"))
            if w < existing_w:
                G.add_edge(lt, rt, key=join_key, **_edge_attrs(j, w))
    return G


def _edge_attrs(j: KBJoinResult, weight: float) -> dict:
    return {
        "weight":             weight,
        "left_table":         j.get("left_table", ""),
        "right_table":        j.get("right_table", ""),
        "left_column":        j.get("left_column", ""),
        "right_column":       j.get("right_column", ""),
        "join_sql":           j.get("join_sql", ""),
        "edge_type":          j.get("edge_type", ""),
        "join_type":          j.get("join_type", "INNER"),
        "cardinality_ratio":  j.get("cardinality_ratio", ""),
        "origin":             j.get("origin", "unknown"),
        "confidence":         j.get("confidence", 1.0),
        "flagged_for_review": j.get("flagged_for_review", False),
    }


# ---------------------------------------------------------------------------
# Edge → KBJoinResult Reconstruction
# ---------------------------------------------------------------------------

def _as_path_graph(G: nx.MultiGraph | nx.MultiDiGraph) -> nx.Graph:
    """Join FK edges are traversable in either direction for path planning."""
    if G.is_directed():
        return G.to_undirected()
    return G


def _edge_to_kb_join(u: str, v: str, G: nx.MultiGraph | nx.MultiDiGraph) -> Optional[KBJoinResult]:
    """Convert a graph edge back to a KBJoinResult."""
    if G.has_edge(u, v):
        edges = G[u][v]
    elif G.is_directed() and G.has_edge(v, u):
        edges = G[v][u]
    else:
        return None
    best_key = min(edges, key=lambda k: edges[k].get("weight", 1.0))
    d = edges[best_key]
    lt = d.get("left_table") or u
    rt = d.get("right_table") or v
    join_sql = d.get("join_sql", "")
    if not join_sql:
        lc = d.get("left_column", "")
        rc = d.get("right_column", "")
        if lc and rc:
            join_sql = f"{lt}.{lc} = {rt}.{rc}"
    cardinality = d.get("cardinality_ratio", "")
    if not cardinality:
        et = d.get("relationship_type") or d.get("edge_type", "?")
        jt = d.get("join_type", "?")
        cardinality = f"{et}/{jt}"

    return KBJoinResult(
        left_table=lt,
        right_table=rt,
        left_column=d.get("left_column", ""),
        right_column=d.get("right_column", ""),
        join_sql=join_sql,
        cardinality_ratio=cardinality,
        edge_type=d.get("relationship_type") or d.get("edge_type", "INFERRED"),
        join_type=d.get("join_type", "INNER"),
        nullable=False,
        origin=d.get("origin", "unknown"),
        confidence=float(d.get("confidence", 1.0)),
        flagged_for_review=d.get("flagged_for_review", False),
        companion_predicates=d.get("companion_predicates", []),
        relationship_semantics=d.get("relationship_semantics", {}),
    )


# ---------------------------------------------------------------------------
# Path → Join List Conversion
# ---------------------------------------------------------------------------

def _path_to_joins(
    G: nx.MultiGraph | nx.MultiDiGraph,
    path_nodes: list[str],
    grounded_set: set[str],
) -> tuple[list[KBJoinResult], list[str]]:
    """Convert an ordered list of node names to KBJoinResult objects."""
    joins: list[KBJoinResult] = []
    for i in range(len(path_nodes) - 1):
        u, v = path_nodes[i], path_nodes[i + 1]
        j = _edge_to_kb_join(u, v, G)
        if j:
            joins.append(j)
    intermediates = [n for n in path_nodes if n not in grounded_set]
    return joins, intermediates


def _join_pair_key(j: KBJoinResult | dict) -> tuple[str, str]:
    left = (j.get("left_table") or j.get("from_table") or "").strip().lower()
    right = (j.get("right_table") or j.get("to_table") or "").strip().lower()
    return tuple(sorted([left, right]))


def merge_join_results(*join_lists: list[KBJoinResult]) -> list[KBJoinResult]:
    """Deduplicate join records by undirected table pair."""
    merged: list[KBJoinResult] = []
    seen: set[tuple[str, str]] = set()
    for joins in join_lists:
        for j in joins:
            key = _join_pair_key(j)
            if not key[0] or not key[1] or key in seen:
                continue
            seen.add(key)
            merged.append(j)
    return merged


def collect_grounded_join_paths(
    G: nx.MultiGraph | nx.MultiDiGraph,
    grounded_tables: list[str],
) -> list[KBJoinResult]:
    """Collect join edges along shortest paths between every grounded pair in G.

    Used to build the validator allowlist when Steiner/min-tree planning returns
    fewer edges than the grounded table set implies (e.g. star topology).
    """
    if G is None or len(grounded_tables) < 2:
        return []

    grounded_set = set(grounded_tables)
    reachable = [t for t in grounded_tables if G.has_node(t)]
    if len(reachable) < 2:
        return []

    path_graph = _as_path_graph(G)
    collected: list[KBJoinResult] = []
    seen: set[tuple[str, str]] = set()
    for i, src in enumerate(reachable):
        for dst in reachable[i + 1 :]:
            try:
                path_nodes = nx.shortest_path(path_graph, src, dst, weight="weight")
            except (nx.NetworkXNoPath, nx.NodeNotFound):
                continue
            path_joins, _ = _path_to_joins(path_graph, path_nodes, grounded_set)
            for j in path_joins:
                key = _join_pair_key(j)
                if key in seen:
                    continue
                seen.add(key)
                collected.append(j)
    return collected


# ---------------------------------------------------------------------------
# 2-table & 3+-table Pathfinding
# ---------------------------------------------------------------------------

def _shortest_path_joins(
    G: nx.MultiGraph | nx.MultiDiGraph,
    src: str,
    dst: str,
    grounded_set: set[str],
) -> tuple[list[KBJoinResult], list[str]]:
    """Dijkstra shortest path between 2 tables."""
    path_graph = _as_path_graph(G)
    try:
        path_nodes = nx.shortest_path(path_graph, src, dst, weight="weight")
    except (nx.NetworkXNoPath, nx.NodeNotFound):
        return [], []
    return _path_to_joins(path_graph, path_nodes, grounded_set)


def _steiner_joins(
    G: nx.MultiGraph | nx.MultiDiGraph,
    targets: list[str],
    grounded_set: set[str],
) -> tuple[list[KBJoinResult], list[str]]:
    """Greedy Steiner tree approximation for 3+ target tables."""
    path_graph = _as_path_graph(G)
    connected: set[str] = {targets[0]}
    remaining: set[str] = set(targets[1:])
    used_edges: list[tuple[str, str]] = []
    all_nodes: list[str] = [targets[0]]

    while remaining:
        best_cost = float("inf")
        best_path: Optional[list[str]] = None
        best_dst: Optional[str] = None

        for src in list(connected):
            try:
                lengths, paths = nx.single_source_dijkstra(path_graph, src, weight="weight")
            except Exception:
                continue
            for dst in remaining:
                if dst in lengths and lengths[dst] < best_cost:
                    best_cost = lengths[dst]
                    best_path = paths[dst]
                    best_dst = dst

        if best_path is None:
            break

        for i in range(len(best_path) - 1):
            u, v = best_path[i], best_path[i + 1]
            if (u, v) not in used_edges and (v, u) not in used_edges:
                used_edges.append((u, v))
            connected.update([u, v])
            if v not in all_nodes:
                all_nodes.append(v)

        remaining.discard(best_dst)

    joins: list[KBJoinResult] = []
    seen: set[tuple[str, str]] = set()
    for u, v in used_edges:
        key = (min(u, v), max(u, v))
        if key in seen:
            continue
        seen.add(key)
        j = _edge_to_kb_join(u, v, path_graph)
        if j:
            joins.append(j)

    intermediates = [n for n in all_nodes if n not in grounded_set]
    return joins, intermediates


# ---------------------------------------------------------------------------
# Governed Path Planner
# ---------------------------------------------------------------------------

def plan_governed_join_paths(
    governed_graph: GovernedGraph | None,
    grounded_tables: list[str],
) -> JoinPlan:
    """Plan join paths strictly using the governed graph.

    If governed_graph is None or no safe path connects all grounded_tables,
    returns JoinPlan with status="no_safe_join_path" or "no_governed_graph"
    and planning_failed=True.
    NEVER queries Qdrant or falls back to vector joins for governed graphs.
    """
    if governed_graph is None:
        return JoinPlan(
            status="no_governed_graph",
            planned_joins=[],
            intermediate_tables=[],
            graph_version="",
            planning_failed=True,
        )

    if len(grounded_tables) < 2:
        return JoinPlan(
            status="success",
            planned_joins=[],
            intermediate_tables=[],
            graph_version=governed_graph.graph_version,
            planning_failed=False,
        )

    G = governed_graph.graph
    grounded_set = set(grounded_tables)

    reachable = [t for t in grounded_tables if G.has_node(t)]
    if len(reachable) < len(grounded_tables):
        logger.warning(
            "[graph_join_planner] Grounded tables %s not present in governed graph",
            set(grounded_tables) - set(reachable),
        )
        return JoinPlan(
            status="no_safe_join_path",
            planned_joins=[],
            intermediate_tables=[],
            graph_version=governed_graph.graph_version,
            planning_failed=True,
        )

    if len(reachable) == 2:
        planned, intermediates = _shortest_path_joins(G, reachable[0], reachable[1], grounded_set)
    else:
        planned, intermediates = _steiner_joins(G, reachable, grounded_set)

    if not planned:
        logger.warning(
            "[graph_join_planner] Governed path finding found no path for tables %s",
            grounded_tables,
        )
        return JoinPlan(
            status="no_safe_join_path",
            planned_joins=[],
            intermediate_tables=[],
            graph_version=governed_graph.graph_version,
            planning_failed=True,
        )

    return JoinPlan(
        status="success",
        planned_joins=planned,
        intermediate_tables=intermediates,
        graph_version=governed_graph.graph_version,
        planning_failed=False,
    )


# ---------------------------------------------------------------------------
# Public Main Entry Point
# ---------------------------------------------------------------------------

def plan_join_paths(
    kb_joins: list[KBJoinResult],
    grounded_tables: list[str],
    G: Optional[nx.MultiGraph | nx.MultiDiGraph | GovernedGraph] = None,
    is_governed: bool = False,
    kb_governed_nlsql_enabled: bool = False,
) -> tuple[list[KBJoinResult], list[str], bool]:
    """Find the minimum-cost join path connecting all grounded tables.

    If G is a GovernedGraph, or is_governed is True, or kb_governed_nlsql_enabled is True,
    strictly enforces governed path planning: returns (planned_joins, intermediates, planning_failed)
    without falling back to Qdrant.
    """
    if isinstance(G, GovernedGraph):
        plan_res = plan_governed_join_paths(G, grounded_tables)
        return plan_res.planned_joins, plan_res.intermediate_tables, plan_res.planning_failed

    if is_governed or kb_governed_nlsql_enabled:
        if G is not None and isinstance(G, (nx.MultiGraph, nx.MultiDiGraph)):
            gov_graph = GovernedGraph(
                graph=G if isinstance(G, nx.MultiDiGraph) else nx.MultiDiGraph(G),
                graph_version="manual",
                graph_checksum="manual",
                company_code="",
                connection_id=0,
            )
            plan_res = plan_governed_join_paths(gov_graph, grounded_tables)
            return plan_res.planned_joins, plan_res.intermediate_tables, plan_res.planning_failed
        else:
            # Governed connection with no graph available -> no fallback to Qdrant
            return [], [], True

    # Legacy / non-governed path
    if len(grounded_tables) < 2:
        return kb_joins, [], False
    if not kb_joins and G is None:
        return kb_joins, [], False

    try:
        graph = G if isinstance(G, (nx.MultiGraph, nx.MultiDiGraph)) else build_nx_graph(kb_joins)
        grounded_set = set(grounded_tables)

        reachable = [t for t in grounded_tables if graph.has_node(t)]
        if len(reachable) < 2:
            return kb_joins, [], False

        if len(reachable) == 2:
            planned, intermediates = _shortest_path_joins(
                graph, reachable[0], reachable[1], grounded_set
            )
        else:
            planned, intermediates = _steiner_joins(graph, reachable, grounded_set)

        if not planned:
            return kb_joins, [], True

        return planned, intermediates, False

    except Exception as exc:
        logger.warning(
            "[graph_join_planner] Legacy path planning failed (%r) — falling back to flat join list",
            exc,
        )
        return kb_joins, [], False
