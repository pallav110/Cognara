"""
Knowledge Base Graph Builder
=============================
Builds a complete, LLM-ready Knowledge Base from Agent 1 (tables) + Agent 3 (relationships).

Design priorities:
  - Agent 3 joins are PRIMARY  (actual column-level join keys)
  - Agent 1 table metadata is SECONDARY  (enriches nodes)
  - ALL relationships are preserved (no lossy dedup — multi-edges stored as a list)
  - KB JSON is structured so an LLM can answer ANY SQL question without ambiguity

Output: knowledge_base.json  (full KB)
        kb_summary.txt       (human-readable quick-ref)
"""

import json
import hashlib
import logging
import os
import sys
from collections import defaultdict
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _lower(s: str) -> str:
    return s.lower().strip() if isinstance(s, str) else ""


def _weight(confidence: float, edge_type: str) -> float:
    """Lower weight = higher preference for join planning."""
    base = {"fk": 0.05, "feedback": 0.10, "inferred": 0.20, "semantic": 0.50}.get(
        edge_type.lower(), 0.40
    )
    return round(base + (1.0 - max(0.0, min(1.0, confidence))), 4)

# ---------------------------------------------------------------------------
# Loaders
# ---------------------------------------------------------------------------

def load_json(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)

# ---------------------------------------------------------------------------
# Step 1 – Parse Agent 1  →  table nodes
# ---------------------------------------------------------------------------
def parse_tables(agent1: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """
    Returns { table_name: table_node } where every field that Agent 1 provides
    is kept.  Nothing is dropped.
    """
    tables: Dict[str, Dict[str, Any]] = {}

    for rec in agent1.get("table_annotations", []):
        sd = rec.get("structureddata", {})
        meta = rec.get("metadata", {})

        name = sd.get("tablename", "")
        if not name:
            continue

        tables[name] = {
            # --- identity ---
            "table_name": name,
            "agent1_id": rec.get("id", ""),
            # --- schema ---
            "columns": meta.get("columns", []),
            "primary_key": sd.get("primarykey", []),
            "foreign_keys": sd.get("foreignkeys", []),   # agent1-declared FKs (often empty)
            # --- classification ---
            "table_type": sd.get("tabletype", "unknown"),
            "has_status_column": sd.get("hasstatuscolumn", False),
            "has_time_columns": sd.get("hastimecolumns", False),
            # --- quality ---
            "confidence": rec.get("confidence", 0.5),
            "embedding_text": rec.get("embeddingtext", ""),
            # --- runtime: filled later ---
            "join_count": 0,           # how many joins touch this table
            "joins_as_left": [],       # join IDs where this table is left
            "joins_as_right": [],      # join IDs where this table is right
            "neighbour_tables": [],    # unique list of directly joinable tables
        }

    return tables

# ---------------------------------------------------------------------------
# Step 2 – Parse Agent 3  →  join edges  (ALL of them, including duplicates)
# ---------------------------------------------------------------------------

def parse_joins(
    agent3: Dict[str, Any],
    tables: Dict[str, Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], Dict[str, List[str]]]:
    """
    Returns:
        joins        – list of every join record (primary source of truth)
        pair_index   – { "tableA||tableB": [join_id, ...] }  (bidirectional lookup)

    Key design decisions
    --------------------
    * We do NOT deduplicate – all 1 113 records are kept.
    * We DO flag the "best" join for each table pair (lowest weight) so the
      query planner can pick it without scanning everything.
    * Tables that appear in joins but NOT in agent1 are auto-created as
      "unknown" nodes so no join is ever silently dropped.
    """
    joins: List[Dict[str, Any]] = []
    pair_index: Dict[str, List[str]] = defaultdict(list)

    # Track best (lowest weight) join per ordered pair for the planner
    best_for_pair: Dict[str, int] = {}   # "lt||rt" -> joins list index
    best_weight: Dict[str, float] = {}

    for rec in agent3.get("relationship_annotations", []):
        sd = rec.get("structureddata", {})
        meta = rec.get("metadata", {})

        lt = sd.get("left_table", "")
        rt = sd.get("right_table", "")
        lc = sd.get("left_column", "")
        rc = sd.get("right_column", "")

        if not (lt and rt and lc and rc):
            continue

        confidence = float(rec.get("confidence", 0.5))
        edge_type  = _lower(sd.get("edgetype", "semantic"))
        join_type  = sd.get("jointype", "INNER")
        # Always use content-hash as join_id so it matches the formula used by
        # connections.py add/edit/delete endpoints and admin_playground chat.
        # The original agent3 "id" (e.g. "a3-0017") is preserved in agent3_id.
        agent3_id  = rec.get("id", "")
        join_id    = hashlib.md5(
            f"{lt}:{lc}:{rt}:{rc}".encode()
        ).hexdigest()

        w = _weight(confidence, edge_type)

        join_obj = {
            # --- identity ---
            "join_id":       join_id,
            "agent3_id":     agent3_id,
            # --- tables & columns (PRIMARY – from Agent 3) ---
            "left_table":    lt,
            "left_column":   lc,
            "right_table":   rt,
            "right_column":  rc,
            # --- join characteristics ---
            "join_type":     join_type,
            "join_sql":      sd.get("joinsql", f"{lt}.{lc} = {rt}.{rc}"),
            "condition":     f"{lt}.{lc} = {rt}.{rc}",
            # --- provenance ---
            "edge_type":     edge_type,
            "origin":        sd.get("origin", "unknown"),
            "nullable":      sd.get("nullable", False),
            # --- quality ---
            "confidence":    confidence,
            "weight":        w,
            "confidence_reason": sd.get("annotations", {}).get("confidence_reason", ""),
            # --- flags (set below) ---
            "is_best_for_pair": False,
            "embedding_text": rec.get("embeddingtext", ""),
        }

        joins.append(join_obj)

        # Auto-create unknown tables so no join is lost
        for t in (lt, rt):
            if t not in tables:
                tables[t] = {
                    "table_name": t,
                    "agent1_id": "",
                    "columns": [],
                    "primary_key": [],
                    "foreign_keys": [],
                    "table_type": "unknown",
                    "has_status_column": False,
                    "has_time_columns": False,
                    "confidence": 0.0,
                    "embedding_text": "",
                    "join_count": 0,
                    "joins_as_left": [],
                    "joins_as_right": [],
                    "neighbour_tables": [],
                }

        # Bidirectional index key (sorted so A-B == B-A)
        pair_key = "||".join(sorted([lt, rt]))
        pair_index[pair_key].append(join_id)

        # Track best per directional pair (lt->rt)
        dir_key = f"{lt}||{rt}"
        if dir_key not in best_weight or w < best_weight[dir_key]:
            best_weight[dir_key] = w
            best_for_pair[dir_key] = len(joins) - 1

    # Mark best-for-pair
    best_indexes = set(best_for_pair.values())
    for index, join in enumerate(joins):
        join["is_best_for_pair"] = index in best_indexes

    return joins, dict(pair_index)

# ---------------------------------------------------------------------------
# Step 3 – Cross-wire tables ↔ joins
# ---------------------------------------------------------------------------

def crosswire(
    tables: Dict[str, Dict[str, Any]],
    joins: List[Dict[str, Any]],
) -> None:
    """Enrich table nodes with join participation info (mutates in place)."""
    for j in joins:
        lt = j["left_table"]
        rt = j["right_table"]
        jid = j["join_id"]

        tables[lt]["join_count"] += 1
        tables[lt]["joins_as_left"].append(jid)
        if rt not in tables[lt]["neighbour_tables"]:
            tables[lt]["neighbour_tables"].append(rt)

        tables[rt]["join_count"] += 1
        tables[rt]["joins_as_right"].append(jid)
        if lt not in tables[rt]["neighbour_tables"]:
            tables[rt]["neighbour_tables"].append(lt)

# ---------------------------------------------------------------------------
# Step 4 – Connected components (pure Python, no networkx needed)
# ---------------------------------------------------------------------------

def connected_components(
    tables: Dict[str, Dict[str, Any]],
    joins: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Union-Find connected components."""
    parent = {t: t for t in tables}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    for j in joins:
        if j["left_table"] in parent and j["right_table"] in parent:
            union(j["left_table"], j["right_table"])

    groups: Dict[str, List[str]] = defaultdict(list)
    for t in tables:
        groups[find(t)].append(t)

    components = []
    for i, (root, members) in enumerate(
        sorted(groups.items(), key=lambda x: -len(x[1])), start=1
    ):
        components.append(
            {
                "component_id": i,
                "size": len(members),
                "tables": sorted(members),
            }
        )
    return components

# ---------------------------------------------------------------------------
# Step 5 – Column-level index  (for LLM column disambiguation)
# ---------------------------------------------------------------------------

def build_column_index(
    tables: Dict[str, Dict[str, Any]],
) -> Dict[str, List[str]]:
    """
    { column_name: [table1, table2, ...] }
    Lets LLM instantly find every table that has a given column.
    """
    idx: Dict[str, List[str]] = defaultdict(list)
    for tname, tdata in tables.items():
        for col in tdata.get("columns", []):
            idx[col].append(tname)
    return dict(idx)

# ---------------------------------------------------------------------------
# Step 6 – Join index  (for LLM fast path join lookup)
# ---------------------------------------------------------------------------

def build_join_index(
    joins: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    {
      "by_table":      { table_name: [join_id, ...] },
      "by_column":     { "table.column": [join_id, ...] },
      "by_pair":       { "tableA||tableB": [join_id, ...] },
      "best_by_pair":  { "tableA||tableB": join_id }   <- directional, lowest weight
    }
    """
    by_table:     Dict[str, List[str]] = defaultdict(list)
    by_column:    Dict[str, List[str]] = defaultdict(list)
    by_pair:      Dict[str, List[str]] = defaultdict(list)
    best_by_pair: Dict[str, str] = {}
    best_w:       Dict[str, float] = {}

    for j in joins:
        jid = j["join_id"]
        lt, lc = j["left_table"], j["left_column"]
        rt, rc = j["right_table"], j["right_column"]
        w      = j["weight"]

        by_table[lt].append(jid)
        by_table[rt].append(jid)

        by_column[f"{lt}.{lc}"].append(jid)
        by_column[f"{rt}.{rc}"].append(jid)

        pair_key = "||".join(sorted([lt, rt]))
        by_pair[pair_key].append(jid)

        dir_key = f"{lt}||{rt}"
        if dir_key not in best_w or w < best_w[dir_key]:
            best_w[dir_key]      = w
            best_by_pair[dir_key] = jid

    return {
        "by_table":     dict(by_table),
        "by_column":    dict(by_column),
        "by_pair":      dict(by_pair),
        "best_by_pair": best_by_pair,
    }


# ---------------------------------------------------------------------------
# Step 7 – Statistics
# ---------------------------------------------------------------------------

def compute_stats(
    tables: Dict[str, Dict[str, Any]],
    joins: List[Dict[str, Any]],
    components: List[Dict[str, Any]],
) -> Dict[str, Any]:
    confidences = [j["confidence"] for j in joins]
    weights     = [j["weight"]     for j in joins]

    edge_type_counts: Dict[str, int] = defaultdict(int)
    join_type_counts: Dict[str, int] = defaultdict(int)
    origin_counts:    Dict[str, int] = defaultdict(int)
    table_type_counts: Dict[str, int] = defaultdict(int)

    for j in joins:
        edge_type_counts[j["edge_type"]] += 1
        join_type_counts[j["join_type"]] += 1
        origin_counts[j["origin"]]       += 1

    for t in tables.values():
        table_type_counts[t["table_type"]] += 1

    def safe_avg(lst):
        return round(sum(lst) / len(lst), 4) if lst else 0

    return {
        "tables": {
            "total": len(tables),
            "by_type": dict(table_type_counts),
            "with_primary_key": sum(
                1 for t in tables.values() if t["primary_key"]
            ),
            "with_status_column": sum(
                1 for t in tables.values() if t["has_status_column"]
            ),
            "with_time_columns": sum(
                1 for t in tables.values() if t["has_time_columns"]
            ),
        },
        "joins": {
            "total": len(joins),
            "unique_table_pairs": len(
                {("||".join(sorted([j["left_table"], j["right_table"]]))) for j in joins}
            ),
            "by_edge_type": dict(edge_type_counts),
            "by_join_type": dict(join_type_counts),
            "by_origin":    dict(origin_counts),
            "best_joins_count": sum(1 for j in joins if j["is_best_for_pair"]),
        },
        "confidence": {
            "min": round(min(confidences), 4) if confidences else 0,
            "max": round(max(confidences), 4) if confidences else 0,
            "avg": safe_avg(confidences),
        },
        "weight": {
            "min":   round(min(weights), 4) if weights else 0,
            "max":   round(max(weights), 4) if weights else 0,
            "avg":   safe_avg(weights),
            "total": round(sum(weights), 4),
        },
        "connectivity": {
            "connected_components": len(components),
            "largest_component_size": components[0]["size"] if components else 0,
            "isolated_tables": sum(1 for c in components if c["size"] == 1),
        },
    }

# ---------------------------------------------------------------------------
# Step 8 – LLM system prompt / instructions block
# ---------------------------------------------------------------------------

LLM_INSTRUCTIONS = """
You are a SQL generation assistant. You have access to a complete Knowledge Base (KB)
that describes every database table, its columns, and all known join relationships.

━━━ How to use this KB ━━━

1. TABLES  (kb.tables)
   Each entry has:
   • columns          – every column in the table
   • primary_key      – PK column(s) if known
   • table_type       – transactional | dimensional | reference | log_event | unknown
   • has_status_column / has_time_columns – flag for soft-delete / audit patterns

2. JOINS  (kb.joins)
   Each entry has:
   • left_table / left_column  → right_table / right_column  (exact column names)
   • join_sql                  – ready-to-use JOIN ON clause
   • join_type                 – INNER / LEFT / RIGHT
   • edge_type                 – fk (most reliable) > inferred > semantic
   • confidence                – 0–1; prefer > 0.80 for high-stakes queries
   • is_best_for_pair          – true = lowest-weight join for this table pair

3. INDEXES  (kb.indexes)
   • indexes.by_table["tablename"]         → list of join_ids touching that table
   • indexes.by_column["table.column"]     → list of join_ids for that exact column
   • indexes.by_pair["tableA||tableB"]     → all join_ids between the pair
   • indexes.best_by_pair["tableA||tableB"]→ single best join_id

4. COLUMN INDEX  (kb.column_index)
   • column_index["column_name"] → [table1, table2, ...] that have this column
   Use this to resolve ambiguous column names in the user query.

5. COMPONENTS  (kb.components)
   Tables are grouped into connected components. Tables in different components
   CANNOT be joined without a bridging table.

━━━ SQL generation rules ━━━

• Always use the join_sql field verbatim for ON clauses.
• Prefer is_best_for_pair=true joins when multiple options exist.
• Prefer fk > inferred > semantic when edge_type differs.
• For soft-delete tables (has_status_column=true), add WHERE status != 'deleted'
  or WHERE deleted_at IS NULL unless the user wants deleted records.
• If a column is ambiguous (in multiple tables), use column_index to pick the
  table that logically fits the user query context.
• When you need to bridge two tables that are not directly joined, use the
  components and join indexes to find the shortest multi-hop path.
"""


# ---------------------------------------------------------------------------
# Main builder
# ---------------------------------------------------------------------------

def build_kb(agent1_path: str, agent3_path: str) -> Dict[str, Any]:
    print("\n" + "=" * 70)
    print("  KNOWLEDGE BASE GRAPH BUILDER")
    print("=" * 70)

    print("\n[1/7] Loading source files …")
    agent1 = load_json(agent1_path)
    agent3 = load_json(agent3_path)
    print(f"      Agent1 records : {agent1.get('summary', {}).get('total_records', '?')}")
    print(f"      Agent3 records : {agent3.get('summary', {}).get('total_relationships', '?')}")

    print("[2/7] Parsing tables (Agent 1 = secondary enrichment) …")
    tables = parse_tables(agent1)
    print(f"      Tables parsed  : {len(tables)}")

    print("[3/7] Parsing joins  (Agent 3 = primary source of truth) …")
    joins, pair_index = parse_joins(agent3, tables)
    print(f"      Joins parsed   : {len(joins)}")
    print(f"      Unique pairs   : {len(pair_index)}")

    print("[4/7] Cross-wiring tables ↔ joins …")
    crosswire(tables, joins)

    print("[5/7] Computing connected components …")
    components = connected_components(tables, joins)
    print(f"      Components     : {len(components)}")
    print(f"      Largest        : {components[0]['size']} tables")

    print("[6/7] Building indexes …")
    column_index = build_column_index(tables)
    join_index   = build_join_index(joins)
    print(f"      Column index   : {len(column_index)} unique column names")
    print(f"      Join index     : {len(join_index['by_table'])} tables indexed")

    print("[7/7] Computing statistics …")
    stats = compute_stats(tables, joins, components)

    # -----------------------------------------------------------------------
    # Assemble final KB
    # -----------------------------------------------------------------------
    kb = {
        "_meta": {
            "version": "2.0",
            "description": (
                "Complete Knowledge Base Graph for SQL generation. "
                "Agent 3 joins are PRIMARY (column-level truth). "
                "Agent 1 table metadata is SECONDARY (schema enrichment). "
                "ALL relationships are preserved."
            ),
            "sources": {
                "agent1": agent1_path,
                "agent3": agent3_path,
            },
            "generated_at": __import__("datetime").datetime.utcnow().isoformat() + "Z",
        },
        "llm_instructions": LLM_INSTRUCTIONS.strip(),
        "statistics": stats,
        # PRIMARY: tables dict  (key = table name)
        "tables": tables,
        # PRIMARY: all joins list  (full records, nothing dropped)
        "joins": joins,
        # INDEXES: for fast LLM lookup
        "indexes": join_index,
        # COLUMN INDEX: for disambiguation
        "column_index": column_index,
        # COMPONENTS: for reachability reasoning
        "components": components,
    }

    return kb

# ---------------------------------------------------------------------------
# Summary text
# ---------------------------------------------------------------------------

def write_summary(kb: Dict[str, Any], path: str) -> None:
    stats = kb["statistics"]
    components = kb["components"]
    lines = [
        "KNOWLEDGE BASE GRAPH – QUICK REFERENCE",
        "=" * 70,
        "",
        f"Tables  : {stats['tables']['total']}",
        f"  by type:",
    ]
    for tt, cnt in sorted(stats["tables"]["by_type"].items()):
        lines.append(f"    {tt:<25} {cnt}")

    lines += [
        "",
        f"Joins   : {stats['joins']['total']}  (ALL records, none dropped)",
        f"  Unique table pairs : {stats['joins']['unique_table_pairs']}",
        f"  by edge_type:",
    ]
    for et, cnt in sorted(stats["joins"]["by_edge_type"].items(), key=lambda x: -x[1]):
        lines.append(f"    {et:<25} {cnt}")

    lines += [
        f"  by origin:",
    ]
    for orig, cnt in sorted(stats["joins"]["by_origin"].items(), key=lambda x: -x[1]):
        lines.append(f"    {orig:<25} {cnt}")

    lines += [
        "",
        f"Confidence : min={stats['confidence']['min']}  "
        f"max={stats['confidence']['max']}  "
        f"avg={stats['confidence']['avg']}",
        f"Weight     : min={stats['weight']['min']}  "
        f"max={stats['weight']['max']}  "
        f"avg={stats['weight']['avg']}",
        "",
        f"Connected Components : {stats['connectivity']['connected_components']}",
        f"Largest Component    : {stats['connectivity']['largest_component_size']} tables",
        f"Isolated Tables      : {stats['connectivity']['isolated_tables']}",
        "",
        "TOP 10 MOST-CONNECTED TABLES",
        "-" * 40,
    ]

    # Top tables by join_count
    sorted_tables = sorted(
        kb["tables"].items(), key=lambda x: -x[1]["join_count"]
    )[:10]
    for tname, tdata in sorted_tables:
        lines.append(
            f"  {tname:<40} joins: {tdata['join_count']}  "
            f"neighbours: {len(tdata['neighbour_tables'])}"
        )

    lines += [
        "",
        "CONNECTED COMPONENTS (top 5 by size)",
        "-" * 40,
    ]
    for comp in components[:5]:
        lines.append(
            f"  Component {comp['component_id']:>3}  "
            f"size={comp['size']:>4}  "
            f"tables: {', '.join(comp['tables'][:8])}"
            + (" …" if len(comp['tables']) > 8 else "")
        )

    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

# ---------------------------------------------------------------------------
# Steiner-tree style join planner  (pure Python, no networkx)
# ---------------------------------------------------------------------------

def plan_joins(
    kb: Dict[str, Any],
    target_tables: List[str],
) -> Dict[str, Any]:
    """
    Given a list of target tables, return the minimal set of joins that
    connects all of them.  Uses Dijkstra on the implicit graph.
    """
    target_tables = [_lower(t) for t in target_tables]
    all_tables    = set(kb["tables"].keys())
    missing       = [t for t in target_tables if t not in all_tables]
    if missing:
        return {"error": f"Unknown tables: {missing}"}
    if len(target_tables) < 2:
        return {"error": "Need at least 2 tables"}

    # Build adjacency: { table: { neighbour: (weight, join_id) } }
    adj: Dict[str, Dict[str, Tuple[float, str]]] = defaultdict(dict)
    for j in kb["joins"]:
        lt, rt, w, jid = j["left_table"], j["right_table"], j["weight"], j["join_id"]
        # Keep best weight per pair in adjacency
        if rt not in adj[lt] or w < adj[lt][rt][0]:
            adj[lt][rt] = (w, jid)
        if lt not in adj[rt] or w < adj[rt][lt][0]:
            adj[rt][lt] = (w, jid)

    import heapq

    def dijkstra(source: str) -> Tuple[Dict[str, float], Dict[str, Optional[str]]]:
        dist: Dict[str, float] = defaultdict(lambda: float("inf"))
        prev: Dict[str, Optional[str]] = {}
        dist[source] = 0.0
        heap = [(0.0, source)]
        while heap:
            d, u = heapq.heappop(heap)
            if d > dist[u]:
                continue
            for v, (w, _) in adj.get(u, {}).items():
                nd = d + w
                if nd < dist[v]:
                    dist[v] = nd
                    prev[v] = u
                    heapq.heappush(heap, (nd, v))
        return dict(dist), prev

    def path(prev, src, dst):
        nodes = []
        cur = dst
        while cur != src:
            if cur not in prev:
                return None  # unreachable
            nodes.append(cur)
            cur = prev[cur]
        nodes.append(src)
        return list(reversed(nodes))

    # Collect all edges needed to span target tables using a greedy Steiner approx
    used_edges: Set[str] = set()  # set of join_ids
    used_tables: Set[str] = set()
    used_tables.add(target_tables[0])

    remaining = set(target_tables[1:])

    while remaining:
        best_path_cost  = float("inf")
        best_path_nodes: List[str] = []
        best_src        = None
        best_dst        = None

        for src in used_tables:
            dist, prev_map = dijkstra(src)
            for dst in remaining:
                if dist[dst] < best_path_cost:
                    p = path(prev_map, src, dst)
                    if p:
                        best_path_cost  = dist[dst]
                        best_path_nodes = p
                        best_src        = src
                        best_dst        = dst

        if not best_path_nodes:
            return {"error": f"Cannot reach some targets: {remaining}"}

        # Add all edges along the best path
        for i in range(len(best_path_nodes) - 1):
            a, b = best_path_nodes[i], best_path_nodes[i + 1]
            used_tables.add(a)
            used_tables.add(b)
            _, jid = adj[a][b]
            used_edges.add(jid)

        remaining.discard(best_dst)

    # Collect join objects
    join_map = {j["join_id"]: j for j in kb["joins"]}
    selected_joins = [join_map[jid] for jid in used_edges if jid in join_map]

    return {
        "status": "success",
        "target_tables": target_tables,
        "tables_in_plan": sorted(used_tables),
        "join_count": len(selected_joins),
        "total_weight": round(sum(j["weight"] for j in selected_joins), 4),
        "joins": [
            {
                "join_id":      j["join_id"],
                "condition":    j["condition"],
                "join_sql":     j["join_sql"],
                "join_type":    j["join_type"],
                "edge_type":    j["edge_type"],
                "confidence":   j["confidence"],
                "weight":       j["weight"],
            }
            for j in sorted(selected_joins, key=lambda x: x["weight"])
        ],
    }

# ---------------------------------------------------------------------------
# Pipeline-facing helpers  (called by langgraph_pipeline.py nodes)
# ---------------------------------------------------------------------------

def _agent1_dict_from_state(state: Dict[str, Any]) -> Dict[str, Any]:
    """
    Wrap state["table_annotations"] into the same dict shape that
    parse_tables() expects: { "table_annotations": [...] }
    """
    annotations = []
    for rec in state.get("table_annotations", []):
        if rec.get("structureddata"):
            annotations.append(rec)
            continue
        table_name = rec.get("table_name") or rec.get("tablename") or ""
        annotations.append({
            "id": rec.get("id", ""),
            "confidence": rec.get("confidence", 0.5),
            "embeddingtext": rec.get("embeddingtext", ""),
            "structureddata": {
                "tablename": table_name,
                "primarykey": rec.get("primary_key", []),
                "foreignkeys": rec.get("foreign_keys", []),
                "tabletype": rec.get("table_type", "unknown"),
                "hasstatuscolumn": rec.get("has_status_column", False),
                "hastimecolumns": rec.get("has_time_columns", False),
            },
            "metadata": {"columns": rec.get("columns", [])},
        })
    return {"table_annotations": annotations}


def _agent3_dict_from_records(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Convert a list of universal KB join records (agent3 / agent12 output)
    into the { "relationship_annotations": [...] } shape that parse_joins() expects.

    Each record has:
      record["id"]                          → join_id
      record["structureddata"]["left_table"] etc.
      record["confidence"]
      record["embeddingtext"]
    """
    annotations = []
    for rec in records:
        sd = rec.get("structureddata") or rec
        annotations.append({
            "id":         rec.get("id", ""),
            "confidence": rec.get("confidence", 0.5),
            "embeddingtext": rec.get("embeddingtext", ""),
            "structureddata": {
                "left_table":  sd.get("left_table", ""),
                "left_column": sd.get("left_column", ""),
                "right_table": sd.get("right_table", ""),
                "right_column": sd.get("right_column", ""),
                "jointype":    sd.get("jointype") or sd.get("join_type", "INNER"),
                "joinsql":     sd.get("joinsql") or sd.get("join_sql", ""),
                "origin":      sd.get("origin", "unknown"),
                "edgetype":    sd.get("edgetype") or sd.get("edge_type", "semantic"),
                "nullable":    sd.get("nullable", False),
                "annotations": sd.get("annotations", {}),
            },
            "metadata": rec.get("metadata", {}),
        })
    return {"relationship_annotations": annotations}

def _assemble_kb(tables: Dict, joins: List, components: List,
                 column_index: Dict, join_index: Dict,
                 stats: Dict, source_label: str) -> Dict[str, Any]:
    """Assemble the final KB dict (shared by both temp and final builders)."""
    import datetime
    return {
        "_meta": {
            "version": "2.0",
            "description": (
                "Complete Knowledge Base Graph for SQL generation. "
                "Agent 3 joins are PRIMARY (column-level truth). "
                "Agent 1 table metadata is SECONDARY (schema enrichment). "
                "ALL relationships are preserved."
            ),
            "sources": {"pipeline": source_label},
            "generated_at": datetime.datetime.utcnow().isoformat() + "Z",
        },
        "llm_instructions": LLM_INSTRUCTIONS.strip(),
        "statistics": stats,
        "tables": tables,
        "joins": joins,
        "indexes": join_index,
        "column_index": column_index,
        "components": components,
    }

async def build_temp_graph(state: Dict[str, Any]) -> Dict[str, Any]:
    """
    LangGraph node — called after Agent 3 (fresh) or after ddl_sub_paths / doc_relationships (incremental).

    In fresh mode: builds from state["table_annotations"] + state["relationship_annotations"].
    In ddl_update / doc_update: fetches existing table+join records from Qdrant, merges with
    the new annotations in state, then builds the full graph over the merged dataset.
    The graph is always rebuilt from scratch — never patched incrementally.
    """
    mode = state.get("pipeline_mode", "fresh")
    logger.info("build_temp_graph: mode=%s", mode)

    if mode in ("ddl_update", "doc_update"):
        # Fetch existing table + join records from Qdrant for this company
        from qdrant_client.models import Filter, FieldCondition, MatchAny, MatchValue
        from knowledge_base.storage.qdrant_kb_store import get_kb_collection_name, get_qdrant_client_async

        company_code = state.get("company_code", "")
        connection_id = state.get("connection_id")
        client       = await get_qdrant_client_async()
        collection   = get_kb_collection_name(company_code, connection_id)
        conn         = str(connection_id)

        qdrant_table_records: List[Dict[str, Any]] = []
        qdrant_join_records:  List[Dict[str, Any]] = []
        offset = None

        while True:
            batch, offset = await client.scroll(
                collection_name=collection,
                scroll_filter=Filter(must=[
                    FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                    FieldCondition(key="connection_id", match=MatchValue(value=conn)),
                    FieldCondition(key="type",         match=MatchAny(any=["table", "join"])),
                ]),
                limit=5000,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
            for pt in batch:
                p = pt.payload or {}
                if p.get("type") == "table":
                    qdrant_table_records.append(p)
                elif p.get("type") == "join":
                    qdrant_join_records.append(p)
            if offset is None:
                break

        logger.info(
            "build_temp_graph: fetched %d table + %d join records from Qdrant",
            len(qdrant_table_records), len(qdrant_join_records),
        )

        # Merge: new records take precedence over existing Qdrant records
        new_table_names_set = {
            n.lower() for n in state.get("new_table_names", [])
        }
        # Keep existing Qdrant tables that were NOT replaced by new annotations
        merged_table_anns = [
            r for r in qdrant_table_records
            if _lower(r.get("structureddata", r).get("tablename", "")) not in new_table_names_set
        ]
        merged_table_anns.extend(state.get("table_annotations", []))

        # Build set of pair_ids for new relationship annotations
        new_pair_ids: set = set()
        for r in state.get("relationship_annotations", []):
            sd = r.get("structureddata", r)
            pid = sd.get("column_pair_id", "")
            if pid:
                new_pair_ids.add(pid)

        merged_join_recs = [
            r for r in qdrant_join_records
            if r.get("structureddata", r).get("column_pair_id", "") not in new_pair_ids
        ]
        merged_join_recs.extend(state.get("relationship_annotations", []))

        agent1_data = {"table_annotations": merged_table_anns}
        agent3_data = _agent3_dict_from_records(merged_join_recs)
    else:
        agent1_data = _agent1_dict_from_state(state)
        agent3_data = _agent3_dict_from_records(state.get("relationship_annotations", []))

    tables = parse_tables(agent1_data)
    joins, _ = parse_joins(agent3_data, tables)
    crosswire(tables, joins)
    components = connected_components(tables, joins)
    column_index = build_column_index(tables)
    join_index = build_join_index(joins)
    stats = compute_stats(tables, joins, components)

    kb = _assemble_kb(tables, joins, components, column_index, join_index,
                      stats, "temp_after_agent3")

    state["graph_temp"] = kb

    logger.info(
        "build_temp_graph: done — %d tables, %d joins, %d components",
        len(tables), len(joins), len(components),
    )
    return state


async def build_final_graph(state: Dict[str, Any]) -> Dict[str, Any]:
    """
    LangGraph node — called after Agent 12 validation completes.

    Builds the authoritative KB from:
      - state["table_annotations"]       (Agent 1 output)
      - state["relationships_validated"] (Agent 12 accepted join records)

    In ddl_update / doc_update modes: fetches existing table+join records from Qdrant,
    merges with the new annotations (new takes precedence), then builds over the merged
    dataset — mirrors build_temp_graph() so the final graph always reflects the full schema.

    Stores the full KB dict in state["graph"] and optionally writes
    knowledge_base.json + kb_summary.txt if _kb_output_path is set.
    """
    mode = state.get("pipeline_mode", "fresh")
    logger.info("build_final_graph: mode=%s — building authoritative KB graph …", mode)

    if mode in ("ddl_update", "doc_update"):
        from qdrant_client.models import Filter, FieldCondition, MatchAny, MatchValue
        from knowledge_base.storage.qdrant_kb_store import get_kb_collection_name, get_qdrant_client_async

        company_code = state.get("company_code", "")
        connection_id = state.get("connection_id")
        client       = await get_qdrant_client_async()
        collection   = get_kb_collection_name(company_code, connection_id)
        conn         = str(connection_id)

        qdrant_table_records: List[Dict[str, Any]] = []
        qdrant_join_records:  List[Dict[str, Any]] = []
        offset = None

        while True:
            batch, offset = await client.scroll(
                collection_name=collection,
                scroll_filter=Filter(must=[
                    FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                    FieldCondition(key="connection_id", match=MatchValue(value=conn)),
                    FieldCondition(key="type",         match=MatchAny(any=["table", "join"])),
                ]),
                limit=5000,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
            for pt in batch:
                p = pt.payload or {}
                if p.get("type") == "table":
                    qdrant_table_records.append(p)
                elif p.get("type") == "join":
                    qdrant_join_records.append(p)
            if offset is None:
                break

        import logging as _logging
        _kb_log = _logging.getLogger(f"kb_run.{company_code}")

        _kb_log.info(
            "[BUILD_FINAL_GRAPH] mode=%s  qdrant_fetched: table=%d  join=%d",
            mode, len(qdrant_table_records), len(qdrant_join_records),
        )
        logger.info(
            "build_final_graph: fetched %d table + %d join records from Qdrant",
            len(qdrant_table_records), len(qdrant_join_records),
        )

        # Tables being added/replaced this run must use fresh annotations, not stale Qdrant copies.
        # Tables being deleted must be stripped from the graph entirely — Qdrant deletion
        # happens later in kb_persist_final, so the records are still present at scroll time.
        new_table_names_set = {
            n.lower() for n in state.get("new_table_names", [])
        }
        deleted_table_names_set = {
            n.lower() for n in state.get("deleted_table_names", [])
        }
        _kb_log.info(
            "[BUILD_FINAL_GRAPH] filter sets — new_tables=%s  deleted_tables=%s",
            sorted(new_table_names_set), sorted(deleted_table_names_set),
        )

        merged_table_anns = [
            r for r in qdrant_table_records
            if _lower(r.get("structureddata", r).get("tablename", "")) not in new_table_names_set
            and _lower(r.get("structureddata", r).get("tablename", "")) not in deleted_table_names_set
        ]
        _dropped_tables = len(qdrant_table_records) - len(merged_table_anns)
        merged_table_anns.extend(state.get("table_annotations", []))
        _kb_log.info(
            "[BUILD_FINAL_GRAPH] table merge — qdrant=%d  dropped(new+deleted)=%d  "
            "fresh_anns=%d  merged_total=%d",
            len(qdrant_table_records), _dropped_tables,
            len(state.get("table_annotations", [])), len(merged_table_anns),
        )

        # Merge: agent12-validated joins override existing Qdrant join records for matching pair_ids.
        # Also strip any join that references a deleted table or deleted column.
        validated_joins = state.get("relationships_validated", [])
        new_pair_ids: set = set()
        for r in validated_joins:
            sd = r.get("structureddata", r)
            pid = sd.get("column_pair_id", "")
            if pid:
                new_pair_ids.add(pid)

        # Build (table_lower, col_lower) pairs for every deleted column so we can
        # strip joins that use a column endpoint that no longer exists.
        deleted_col_pairs: set = set()
        for tbl, cols in (state.get("deleted_columns") or {}).items():
            for col in cols:
                deleted_col_pairs.add((_lower(tbl), _lower(col)))

        def _join_references_deleted_col(r: dict) -> bool:
            sd = r.get("structureddata", r)
            lt = _lower(sd.get("left_table", ""))
            lc = _lower(sd.get("left_column", ""))
            rt = _lower(sd.get("right_table", ""))
            rc = _lower(sd.get("right_column", ""))
            return (lt, lc) in deleted_col_pairs or (rt, rc) in deleted_col_pairs

        merged_join_recs = [
            r for r in qdrant_join_records
            if r.get("structureddata", r).get("column_pair_id", "") not in new_pair_ids
            and _lower(r.get("structureddata", r).get("left_table", "")) not in deleted_table_names_set
            and _lower(r.get("structureddata", r).get("right_table", "")) not in deleted_table_names_set
            and not _join_references_deleted_col(r)
        ]
        _dropped_joins = len(qdrant_join_records) - len(merged_join_recs)
        merged_join_recs.extend(validated_joins)
        _kb_log.info(
            "[BUILD_FINAL_GRAPH] join merge — qdrant=%d  dropped(new_pair+deleted_ref)=%d  "
            "validated_joins=%d  merged_total=%d  deleted_col_pairs=%s",
            len(qdrant_join_records), _dropped_joins,
            len(validated_joins), len(merged_join_recs),
            sorted(f"{t}.{c}" for t, c in deleted_col_pairs),
        )

        agent1_data = {"table_annotations": merged_table_anns}
        agent3_data = _agent3_dict_from_records(merged_join_recs)
    else:
        agent1_data = _agent1_dict_from_state(state)
        validated_joins = state.get("relationships_validated", [])
        agent3_data = _agent3_dict_from_records(validated_joins)

    tables = parse_tables(agent1_data)
    joins, _ = parse_joins(agent3_data, tables)
    crosswire(tables, joins)
    components = connected_components(tables, joins)
    column_index = build_column_index(tables)
    join_index = build_join_index(joins)
    stats = compute_stats(tables, joins, components)

    kb = _assemble_kb(tables, joins, components, column_index, join_index,
                      stats, "final_after_agent12")

    state["graph"] = kb

    # Log built-graph table names so deleted tables can be confirmed absent in KB_run_logs.
    if mode in ("ddl_update", "doc_update"):
        import logging as _logging
        _kb_log2 = _logging.getLogger(f"kb_run.{state.get('company_code', '')}")
        _built_table_names = sorted(kb.get("tables", {}).keys())
        _kb_log2.info(
            "[BUILD_FINAL_GRAPH] graph built — tables_in_graph=%d  names=%s",
            len(_built_table_names), _built_table_names,
        )

    # Get output path (if provided)
    kb_path = state.get("_kb_output_path")

    # Build a concise summary of what was produced
    graph_build_summary = {
        "status": "complete",
        "tables": stats["tables"]["total"],
        "joins": stats["joins"]["total"],
        "unique_pairs": stats["joins"]["unique_table_pairs"],
        "connected_components": stats["connectivity"]["connected_components"],
        "largest_component": stats["connectivity"]["largest_component_size"],
        "isolated_tables": stats["connectivity"]["isolated_tables"],
        "avg_confidence": stats["confidence"]["avg"],
        "kb_output_path": kb_path,
    }
    state["graph_build_summary"] = graph_build_summary

    # Write knowledge_base.json if path provided
    if kb_path:
        try:
            os.makedirs(os.path.dirname(kb_path), exist_ok=True)
            with open(kb_path, "w", encoding="utf-8") as f:
                json.dump(kb, f, indent=2, ensure_ascii=False)
            logger.info("build_final_graph: KB written to %s", kb_path)

            # Also write summary alongside
            summary_path = kb_path.replace(".json", "_summary.txt")
            write_summary(kb, summary_path)
            logger.info("build_final_graph: summary written to %s", summary_path)
        except Exception as e:
            logger.warning("build_final_graph: could not write KB file: %s", e)

    logger.info(
        "build_final_graph: done — %d tables, %d joins, %d components",
        len(tables), len(joins), len(components),
    )
    return state


def serialize_graph(graph: Dict[str, Any], path: str) -> None:
    """
    Write a KB dict to a JSON file.
    Called by _graph_persist_final in langgraph_pipeline.py.
    """
    import os as _os
    _os.makedirs(_os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(graph, f, indent=2, ensure_ascii=False)
    logger.info("serialize_graph: written to %s", path)

# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    if len(sys.argv) < 3:
        print(
            "Usage:\n"
            "  Build KB only:\n"
            "    python kb_graph_builder.py agent1 agent3_1\n\n"
            "  Build KB + plan joins for target tables:\n"
            "    python kb_graph_builder.py agent1 agent3_1 table1 table2 table3"
        )
        sys.exit(1)

    agent1_path = sys.argv[1]
    agent3_path = sys.argv[2]
    target_tables = sys.argv[3:]

    # ── Build KB ────────────────────────────────────────────────────────────
    kb = build_kb(agent1_path, agent3_path)

    # ── Save KB ─────────────────────────────────────────────────────────────
    kb_path      = "knowledge_base.json"
    summary_path = "kb_summary.txt"

    print(f"\n💾 Saving KB to {kb_path} …")
    with open(kb_path, "w", encoding="utf-8") as f:
        json.dump(kb, f, indent=2, ensure_ascii=False)
    print(f"   ✓  {kb_path}")

    write_summary(kb, summary_path)
    print(f"   ✓  {summary_path}")

    # ── Print summary ───────────────────────────────────────────────────────
    print()
    with open(summary_path) as f:
        print(f.read())

    # ── Optional: join planning ──────────────────────────────────────────────
    if target_tables:
        print("=" * 70)
        print(f"JOIN PLAN  →  {', '.join(target_tables)}")
        print("=" * 70)

        plan = plan_joins(kb, target_tables)

        if "error" in plan:
            print(f"✗ {plan['error']}")
        else:
            print(f"\nTables in plan  : {', '.join(plan['tables_in_plan'])}")
            print(f"Joins required  : {plan['join_count']}")
            print(f"Total weight    : {plan['total_weight']}")
            print("\nJOIN CONDITIONS:")
            for i, j in enumerate(plan["joins"], 1):
                print(f"  {i}. {j['join_sql']}")
                print(f"     type={j['join_type']}  edge={j['edge_type']}  "
                      f"conf={j['confidence']}  weight={j['weight']}")

        # Save plan
        plan_path = "join_plan.json"
        with open(plan_path, "w", encoding="utf-8") as f:
            json.dump(plan, f, indent=2)
        print(f"\n✓ Join plan saved to {plan_path}")

    print("\n" + "=" * 70)
    print("  DONE")
    print("=" * 70)

if __name__ == "__main__":
    main()
