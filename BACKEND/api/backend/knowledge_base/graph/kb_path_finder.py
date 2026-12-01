"""
KB Path Finder
==============
Loads knowledge_base.json and finds the shortest connecting path
between 2 or more tables using Dijkstra / greedy Steiner tree.

Usage:
  py kb_path_finder.py knowledge_base.json table1 table2
  py kb_path_finder.py knowledge_base.json table1 table2 table3 ...

Output:
  - Prints join plan to console
  - Saves result to path_result.json
"""

import json
import sys
from difflib import get_close_matches
from collections import defaultdict

import networkx as nx


# ── Load ─────────────────────────────────────────────────────────────────────

def load_kb(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


# ── Build undirected weighted graph from KB JSON ──────────────────────────────

def build_graph(kb: dict, best_only: bool = True) -> nx.Graph:
    """
    Builds an undirected Graph where:
      - nodes  = table names
      - edges  = joins (weight = join.weight, lower = better path)

    best_only=True  → only is_best_for_pair joins (cleaner, faster)
    best_only=False → all joins (fallback for disconnected pairs)
    """
    G = nx.Graph()

    for tname, tdata in kb["tables"].items():
        G.add_node(tname,
                   table_type=tdata.get("table_type", "unknown"),
                   join_count=tdata.get("join_count", 0),
                   col_count=len(tdata.get("columns", [])))

    for j in kb["joins"]:
        if best_only and not j.get("is_best_for_pair", False):
            continue
        lt, rt = j["left_table"], j["right_table"]
        w = j.get("weight", 0.5)
        # If edge already exists keep the lower weight one
        if G.has_edge(lt, rt):
            if w < G[lt][rt]["weight"]:
                G[lt][rt].update(_join_attrs(j))
        else:
            G.add_edge(lt, rt, **_join_attrs(j))

    return G


def _join_attrs(j: dict) -> dict:
    return {
        "join_id":    j["join_id"],
        "weight":     j.get("weight", 0.5),
        "confidence": j.get("confidence", 0.5),
        "edge_type":  j.get("edge_type", "semantic"),
        "join_type":  j.get("join_type", "INNER"),
        "join_sql":   j.get("join_sql", ""),
        "condition":  j.get("condition", ""),
        "left_table": j["left_table"],
        "right_table": j["right_table"],
        "left_column": j.get("left_column", ""),
        "right_column": j.get("right_column", ""),
    }


# ── Table name resolver (fuzzy match) ────────────────────────────────────────

def resolve_table(name: str, kb: dict) -> str:
    """Returns exact table name or raises with suggestions."""
    tables = list(kb["tables"].keys())
    if name in tables:
        return name
    # case-insensitive exact
    lower_map = {t.lower(): t for t in tables}
    if name.lower() in lower_map:
        return lower_map[name.lower()]
    # fuzzy
    suggestions = get_close_matches(name.lower(), lower_map.keys(), n=5, cutoff=0.5)
    hint = f"  Did you mean: {[lower_map[s] for s in suggestions]}" if suggestions else ""
    raise ValueError(f"Table '{name}' not found in KB.{hint}")


# ── Component lookup ──────────────────────────────────────────────────────────

def get_component(table: str, kb: dict) -> int:
    for comp in kb["components"]:
        if table in comp["tables"]:
            return comp["component_id"]
    return -1


# ── Shortest path between exactly 2 tables ───────────────────────────────────

def shortest_path_2(G: nx.Graph, kb: dict, src: str, dst: str) -> dict:
    """Dijkstra shortest path between two tables."""
    if not G.has_node(src) or not G.has_node(dst):
        return {"error": f"Node missing in graph: {src} or {dst}"}

    # Check same component first
    c_src = get_component(src, kb)
    c_dst = get_component(dst, kb)
    if c_src != c_dst and c_src != -1 and c_dst != -1:
        return {
            "error": f"'{src}' (component {c_src}) and '{dst}' (component {c_dst}) "
                     f"are in different connected components — no path exists."
        }

    try:
        path_nodes = nx.shortest_path(G, src, dst, weight="weight")
    except nx.NetworkXNoPath:
        return {"error": f"No path found between '{src}' and '{dst}'."}
    except nx.NodeNotFound as e:
        return {"error": str(e)}

    return _build_result([src, dst], path_nodes, G, kb)


# ── Steiner tree approximation for 3+ tables ─────────────────────────────────

def connect_tables(G: nx.Graph, kb: dict, targets: list) -> dict:
    """
    Greedy Steiner tree: iteratively connects the cheapest reachable
    target from the already-connected set.
    
    Returns separate paths for each connected component.
    """
    # Group targets by component FIRST
    components_map = defaultdict(list)
    for t in targets:
        comp = get_component(t, kb)
        components_map[comp].append(t)

    # If multiple components, process each separately
    if len(components_map) > 1:
        result = {
            "status": "partial_success",
            "target_tables": targets,
            "connectivity": {}
        }
        
        for comp_id, comp_tables in components_map.items():
            if comp_id == -1:
                # Isolated table
                result["connectivity"][f"isolated_{comp_tables[0]}"] = {
                    "tables": comp_tables,
                    "status": "isolated",
                    "note": "No joins available"
                }
            else:
                # Process this component
                if len(comp_tables) == 1:
                    result["connectivity"][f"component_{comp_id}"] = {
                        "tables": comp_tables,
                        "path": comp_tables,
                        "joins": []
                    }
                else:
                    comp_result = _steiner_tree(G, kb, comp_tables)
                    result["connectivity"][f"component_{comp_id}"] = comp_result
        
        return result

    # All in same component - use Steiner tree
    if len(targets) == 2:
        result = shortest_path_2(G, kb, targets[0], targets[1])
        if "error" not in result:
            return {
                "status": "success",
                "target_tables": targets,
                "path": result["path"],
                "hops": result["hops"],
                "total_weight": result["total_weight"],
                "avg_confidence": result["avg_confidence"],
                "joins": result["joins"]
            }
        return result
    
    result = _steiner_tree(G, kb, targets)
    if "error" not in result:
        return {
            "status": "success",
            "target_tables": targets,
            "path": result["path"],
            "hops": len(result["joins"]),
            "total_weight": round(sum(j["weight"] for j in result["joins"]), 4),
            "avg_confidence": round(sum(j["confidence"] for j in result["joins"]) / len(result["joins"]), 4) if result["joins"] else 0,
            "joins": result["joins"]
        }
    return result


def _steiner_tree(G: nx.Graph, kb: dict, targets: list) -> dict:
    """Greedy Steiner tree for targets in same component."""
    if len(targets) == 1:
        return {
            "tables": targets,
            "path": targets,
            "joins": []
        }
    
    if len(targets) == 2:
        result = shortest_path_2(G, kb, targets[0], targets[1])
        if "error" not in result:
            return {
                "tables": targets,
                "path": result["path"],
                "joins": result["joins"]
            }
        return result

    connected = {targets[0]}
    remaining = set(targets[1:])
    all_path_nodes = list(targets[:1])
    used_edges = []

    while remaining:
        best_cost = float("inf")
        best_path = None
        best_src  = None
        best_dst  = None

        for src in connected:
            try:
                lengths, paths = nx.single_source_dijkstra(G, src, weight="weight")
            except Exception:
                continue
            for dst in remaining:
                if dst in lengths and lengths[dst] < best_cost:
                    best_cost = lengths[dst]
                    best_path = paths[dst]
                    best_src  = src
                    best_dst  = dst

        if best_path is None:
            return {"error": f"Cannot reach tables: {remaining}"}

        # Add intermediate nodes + edges
        for i in range(len(best_path) - 1):
            u, v = best_path[i], best_path[i + 1]
            edge_tuple = (u, v)
            # Avoid duplicate edges
            if edge_tuple not in used_edges:
                used_edges.append(edge_tuple)
            connected.add(u)
            connected.add(v)
            if v not in all_path_nodes:
                all_path_nodes.append(v)

        remaining.discard(best_dst)

    # Build result with all joins - ensure all edges in path are included
    hops = []
    seen_edges = set()
    
    for u, v in used_edges:
        edge_key = (u, v)
        if edge_key in seen_edges:
            continue
        seen_edges.add(edge_key)
        
        if G.has_edge(u, v):
            d = G[u][v]
            left_col = d.get("left_column", "")
            right_col = d.get("right_column", "")
            join_sql = d.get("join_sql", "")
            
            if not join_sql and left_col and right_col:
                join_sql = f"{u}.{left_col} = {v}.{right_col}"
            
            hops.append({
                "from":           u,
                "to":             v,
                "left_table":     u,
                "left_column":    left_col,
                "right_table":    v,
                "right_column":   right_col,
                "join_sql":       join_sql,
                "condition":      d.get("condition", ""),
                "join_type":      d.get("join_type", "INNER"),
                "edge_type":      d.get("edge_type", "semantic"),
                "confidence":     d.get("confidence", 0.0),
                "weight":         d.get("weight", 0.0),
                "join_id":        d.get("join_id", ""),
            })

    return {
        "tables": targets,
        "path": all_path_nodes,
        "joins": hops
    }


# ── Build result dict ─────────────────────────────────────────────────────────

def _build_result(targets: list, path_nodes: list, G: nx.Graph,
                  kb: dict, edge_list: list = None) -> dict:
    if edge_list is None:
        edge_list = [(path_nodes[i], path_nodes[i+1])
                     for i in range(len(path_nodes)-1)]

    hops = []
    for u, v in edge_list:
        if G.has_edge(u, v):
            d = G[u][v]
            left_col = d.get("left_column", "")
            right_col = d.get("right_column", "")
            join_sql = d.get("join_sql", "")
            
            # Fallback: construct join_sql if not available
            if not join_sql and left_col and right_col:
                join_sql = f"{u}.{left_col} = {v}.{right_col}"
            
            hops.append({
                "from":           u,
                "to":             v,
                "left_table":     u,
                "left_column":    left_col,
                "right_table":    v,
                "right_column":   right_col,
                "join_sql":       join_sql,
                "condition":      d.get("condition", ""),
                "join_type":      d.get("join_type", "INNER"),
                "edge_type":      d.get("edge_type", "semantic"),
                "confidence":     d.get("confidence", 0.0),
                "weight":         d.get("weight", 0.0),
                "join_id":        d.get("join_id", ""),
            })

    total_weight = round(sum(h["weight"] for h in hops), 4)
    avg_conf     = round(sum(h["confidence"] for h in hops) / len(hops), 4) if hops else 0

    return {
        "status":        "success",
        "target_tables": targets,
        "path":          path_nodes,
        "hops":          len(hops),
        "total_weight":  total_weight,
        "avg_confidence": avg_conf,
        "joins":         hops,
    }


# ── Pretty print ──────────────────────────────────────────────────────────────

def print_result(result: dict):
    if "error" in result:
        print(f"\n✗  ERROR: {result['error']}")
        if "components" in result:
            for comp_id, tables in result["components"].items():
                print(f"   Component {comp_id}: {tables}")
        return

    if result.get("status") == "partial_success":
        print("\n" + "=" * 70)
        print(f"  PARTIAL SUCCESS - MULTIPLE COMPONENTS")
        print("=" * 70)
        for comp_key, comp_data in result.get("connectivity", {}).items():
            print(f"\n  {comp_key}:")
            if comp_data.get("status") == "isolated":
                print(f"    Tables: {comp_data['tables']}")
                print(f"    Status: ISOLATED (no joins)")
            else:
                print(f"    Tables: {comp_data['tables']}")
                print(f"    Path: {' → '.join(comp_data['path'])}")
                print(f"    Joins: {len(comp_data['joins'])}")
                for i, j in enumerate(comp_data["joins"], 1):
                    print(f"      {i}. {j['join_sql']}")
        print("=" * 70)
        return

    print("\n" + "=" * 70)
    print(f"  PATH FOUND")
    print("=" * 70)
    print(f"  Targets      : {' → '.join(result['target_tables'])}")
    print(f"  Full path    : {' → '.join(result['path'])}")
    print(f"  Hops         : {result['hops']}")
    print(f"  Total weight : {result['total_weight']}")
    print(f"  Avg conf     : {result['avg_confidence']}")
    print()
    print("  JOIN PLAN:")
    print("  " + "-" * 66)
    for i, j in enumerate(result["joins"], 1):
        print(f"  {i}. {j['join_sql']}")
        print(f"     type={j['join_type']}  edge={j['edge_type']}  "
              f"conf={j['confidence']}  weight={j['weight']}")
    print("=" * 70)


# ── CLI ───────────────────────────────────────────────────────────────────────

def main():
    if len(sys.argv) < 4:
        print("Usage: py kb_path_finder.py knowledge_base.json table1 table2 [table3 ...]")
        sys.exit(1)

    kb_path = sys.argv[1]
    raw_targets = sys.argv[2:]

    print(f"Loading KB: {kb_path}")
    kb = load_kb(kb_path)
    print(f"  Tables: {kb['statistics']['tables']['total']}  "
          f"Joins: {kb['statistics']['joins']['total']}")

    # Resolve table names (with fuzzy fallback)
    targets = []
    for name in raw_targets:
        try:
            targets.append(resolve_table(name, kb))
        except ValueError as e:
            print(f"✗ {e}")
            sys.exit(1)

    print(f"\nBuilding graph (best joins only) …")
    G = build_graph(kb, best_only=True)
    print(f"  Nodes: {G.number_of_nodes()}  Edges: {G.number_of_edges()}")

    print(f"\nFinding path: {' → '.join(targets)}")
    result = connect_tables(G, kb, targets)

    # If no path on best-only graph, retry with all joins
    if "error" in result and "component" not in result.get("error", ""):
        print("  No path on best-joins graph — retrying with all joins …")
        G_full = build_graph(kb, best_only=False)
        result = connect_tables(G_full, kb, targets)

    print_result(result)

    out_path = "path_result.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)
    print(f"\n✓ Result saved to {out_path}")


if __name__ == "__main__":
    main()
