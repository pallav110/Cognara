"""
Surgical graph_data patcher for join mutations.

Called by add_table_join / edit_table_join / delete_table_join after the DB
and Qdrant updates are done.  If no KBPipelineArtifact row exists yet the
function returns False (non-fatal — KB pipeline hasn't run for this connection).
"""

import json
import logging
from collections import defaultdict

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Weight — mirrors build_graph.py _weight()
# ---------------------------------------------------------------------------

def _weight(confidence: float, edge_type: str) -> float:
    base = {"fk": 0.05, "feedback": 0.10, "inferred": 0.20, "semantic": 0.50}.get(
        (edge_type or "").lower(), 0.40
    )
    return round(base + (1.0 - max(0.0, min(1.0, confidence))), 4)


# ---------------------------------------------------------------------------
# Build a graph-compatible join entry from a joins_json entry
# ---------------------------------------------------------------------------

def _to_graph_entry(entry: dict) -> dict:
    """
    Promote a joins_json entry (thin) to the richer graph_data joins format.
    User-defined joins always get confidence=1.0 / origin=user_defined.
    """
    lt = entry["left_table"]
    lc = entry["left_column"]
    rt = entry["right_table"]
    rc = entry["right_column"]
    join_type = entry.get("join_type") or "INNER"
    # Normalise edge_type to lowercase to match Agent-3 convention in graph_data
    edge_type = (entry.get("edge_type") or "inferred").lower()
    join_sql = entry.get("join_sql") or f"{lt}.{lc} = {rt}.{rc}"
    join_desc = entry.get("join_desc") or ""
    join_id = entry["join_id"]
    confidence = 1.0

    return {
        "join_id": join_id,
        "agent3_id": join_id,
        "left_table": lt,
        "left_column": lc,
        "right_table": rt,
        "right_column": rc,
        "join_type": join_type,
        "join_sql": join_sql,
        "condition": join_sql,
        "edge_type": edge_type,
        "origin": "user_defined",
        "nullable": True,
        "confidence": confidence,
        "weight": _weight(confidence, edge_type),
        "confidence_reason": join_desc,
        "is_best_for_pair": False,  # recomputed below
        "embedding_text": (
            f"join: {lt}.{lc} → {rt}.{rc} [{edge_type.upper()}]"
            + (f" | {join_desc}" if join_desc else "")
        ),
    }


# ---------------------------------------------------------------------------
# Derived data recomputation
# ---------------------------------------------------------------------------

def _recompute_is_best_for_pair(joins: list) -> list:
    best: dict[str, tuple] = {}  # dir_key -> (weight, join_id)
    for j in joins:
        key = f"{j['left_table']}||{j['right_table']}"
        w = j.get("weight", 1.0)
        if key not in best or w < best[key][0]:
            best[key] = (w, j["join_id"])
    best_ids = {jid for _, jid in best.values()}
    for j in joins:
        j["is_best_for_pair"] = j["join_id"] in best_ids
    return joins


def _rebuild_indexes(joins: list) -> dict:
    by_table: dict = defaultdict(list)
    by_column: dict = defaultdict(list)
    by_pair: dict = defaultdict(list)
    best_by_pair: dict = {}
    best_w: dict = {}

    for j in joins:
        jid = j["join_id"]
        lt, lc = j["left_table"], j["left_column"]
        rt, rc = j["right_table"], j["right_column"]
        w = j["weight"]

        by_table[lt].append(jid)
        by_table[rt].append(jid)
        by_column[f"{lt}.{lc}"].append(jid)
        by_column[f"{rt}.{rc}"].append(jid)

        pair_key = "||".join(sorted([lt, rt]))
        by_pair[pair_key].append(jid)

        dir_key = f"{lt}||{rt}"
        if dir_key not in best_w or w < best_w[dir_key]:
            best_w[dir_key] = w
            best_by_pair[dir_key] = jid

    return {
        "by_table": dict(by_table),
        "by_column": dict(by_column),
        "by_pair": dict(by_pair),
        "best_by_pair": best_by_pair,
    }


def _rebuild_table_join_refs(tables: dict, joins: list) -> dict:
    """Recompute joins_as_left, joins_as_right, join_count, neighbour_tables."""
    for tname in tables:
        tables[tname]["joins_as_left"] = []
        tables[tname]["joins_as_right"] = []
        tables[tname]["join_count"] = 0
        tables[tname]["neighbour_tables"] = []

    neighbours: dict[str, set] = {t: set() for t in tables}

    for j in joins:
        jid = j["join_id"]
        lt, rt = j["left_table"], j["right_table"]
        if lt in tables:
            tables[lt]["joins_as_left"].append(jid)
            neighbours[lt].add(rt)
        if rt in tables:
            tables[rt]["joins_as_right"].append(jid)
            neighbours[rt].add(lt)

    for tname in tables:
        tables[tname]["join_count"] = (
            len(tables[tname]["joins_as_left"]) + len(tables[tname]["joins_as_right"])
        )
        tables[tname]["neighbour_tables"] = sorted(neighbours[tname])

    return tables


def _recompute_statistics(graph: dict) -> dict:
    joins = graph.get("joins", [])
    components = graph.get("components", [])

    by_edge: dict = defaultdict(int)
    by_join_type: dict = defaultdict(int)
    by_origin: dict = defaultdict(int)
    pairs: set = set()
    best_count = 0
    conf_vals, w_vals = [], []

    for j in joins:
        by_edge[j.get("edge_type", "unknown")] += 1
        by_join_type[j.get("join_type", "unknown")] += 1
        by_origin[j.get("origin", "unknown")] += 1
        pairs.add("||".join(sorted([j["left_table"], j["right_table"]])))
        if j.get("is_best_for_pair"):
            best_count += 1
        if "confidence" in j:
            conf_vals.append(j["confidence"])
        if "weight" in j:
            w_vals.append(j["weight"])

    stats = graph.get("statistics", {})
    stats["joins"] = {
        "total": len(joins),
        "unique_table_pairs": len(pairs),
        "by_edge_type": dict(by_edge),
        "by_join_type": dict(by_join_type),
        "by_origin": dict(by_origin),
        "best_joins_count": best_count,
    }

    if conf_vals:
        stats["confidence"] = {
            "min": round(min(conf_vals), 4),
            "max": round(max(conf_vals), 4),
            "avg": round(sum(conf_vals) / len(conf_vals), 4),
        }
    if w_vals:
        stats["weight"] = {
            "min": round(min(w_vals), 4),
            "max": round(max(w_vals), 4),
            "avg": round(sum(w_vals) / len(w_vals), 4),
            "total": round(sum(w_vals), 4),
        }

    largest = max((c["size"] for c in components), default=0)
    isolated = sum(1 for c in components if c["size"] == 1)
    stats["connectivity"] = {
        "connected_components": len(components),
        "largest_component_size": largest,
        "isolated_tables": isolated,
    }

    return stats


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

async def patch_graph_for_join(
    db: AsyncSession,
    company_code: str,
    connection_id: int,
    operation: str,       # "add" | "update" | "delete"
    new_entry: dict | None,
    old_entry: dict | None,
) -> bool:
    """
    Surgically update graph_data in kb_pipeline_artifacts for a join mutation.

    Looks up the latest artifact row by (company_code, connection_id).
    Returns True on success, False if no artifact exists yet (non-fatal).
    """
    from models import KBPipelineArtifact
    from knowledge_base.graph.build_graph import connected_components

    target_id = (new_entry or old_entry or {}).get("join_id", "?")
    print(f"\n[GRAPH_PATCH] ── Starting op={operation} join_id={target_id} company={company_code} connection={connection_id}")

    result = await db.execute(
        select(KBPipelineArtifact)
        .where(
            KBPipelineArtifact.company_code == str(company_code),
            KBPipelineArtifact.connection_id == connection_id,
        )
        .order_by(KBPipelineArtifact.created_at.desc())
        .limit(1)
    )
    artifact = result.scalar_one_or_none()
    if artifact is None:
        print(f"[GRAPH_PATCH] ✗ No KBPipelineArtifact row found for company={company_code} connection={connection_id} — graph not updated")
        logger.info(
            "[graph_patch] No artifact for company=%s connection=%s — skip",
            company_code, connection_id,
        )
        return False
    if not artifact.graph_data:
        print(f"[GRAPH_PATCH] ✗ Artifact row found (id={artifact.id}) but graph_data is empty — graph not updated")
        return False

    print(f"[GRAPH_PATCH] ✓ Artifact found (id={artifact.id}, created_at={artifact.created_at})")

    try:
        graph = json.loads(artifact.graph_data)
    except (json.JSONDecodeError, TypeError):
        print(f"[GRAPH_PATCH] ✗ graph_data is invalid JSON — graph not updated")
        logger.warning("[graph_patch] graph_data invalid JSON — skip")
        return False

    joins: list = graph.get("joins", [])
    tables: dict = graph.get("tables", {})
    joins_before = len(joins)
    print(f"[GRAPH_PATCH] Graph loaded — joins_before={joins_before}, tables={len(tables)}")

    if operation == "add":
        if not new_entry:
            print(f"[GRAPH_PATCH] ✗ add operation called with no new_entry")
            return False
        graph_entry = _to_graph_entry(new_entry)
        joins.append(graph_entry)
        print(f"[GRAPH_PATCH] ✓ Appended new join to graph: {graph_entry['left_table']}.{graph_entry['left_column']} → {graph_entry['right_table']}.{graph_entry['right_column']} [weight={graph_entry['weight']}]")

    elif operation == "update":
        if not new_entry or not old_entry:
            print(f"[GRAPH_PATCH] ✗ update operation called with missing new_entry or old_entry")
            return False
        old_id = old_entry["join_id"]
        graph_entry = _to_graph_entry(new_entry)
        replaced = False
        for i, j in enumerate(joins):
            if j["join_id"] == old_id:
                joins[i] = graph_entry
                replaced = True
                break
        if replaced:
            print(f"[GRAPH_PATCH] ✓ Replaced join in graph: old_id={old_id[:8]}... → new_id={graph_entry['join_id'][:8]}...")
        else:
            joins.append(graph_entry)
            print(f"[GRAPH_PATCH] ⚠ Old join_id={old_id[:8]}... not found in graph — appended as new entry")

    elif operation == "delete":
        if not old_entry:
            print(f"[GRAPH_PATCH] ✗ delete operation called with no old_entry")
            return False
        old_id = old_entry.get("join_id", "")
        joins_before_delete = len(joins)
        # Try exact join_id match first
        joins = [j for j in joins if j["join_id"] != old_id]
        if len(joins) < joins_before_delete:
            print(f"[GRAPH_PATCH] ✓ Removed join from graph: join_id={old_id[:8] if old_id else '?'}...")
        else:
            # Fall back to identity match (case-insensitive) — join_ids may differ
            # between the doc_record_map and graph_data when different code paths
            # compute them from table/column names with different case conventions.
            _lt = (old_entry.get("left_table",  "") or "").lower()
            _lc = (old_entry.get("left_column", "") or "").lower()
            _rt = (old_entry.get("right_table", "") or "").lower()
            _rc = (old_entry.get("right_column","") or "").lower()
            if _lt and _lc and _rt and _rc:
                joins = [
                    j for j in joins
                    if not (
                        j.get("left_table",  "").lower() == _lt and
                        j.get("left_column", "").lower() == _lc and
                        j.get("right_table", "").lower() == _rt and
                        j.get("right_column","").lower() == _rc
                    )
                ]
                if len(joins) < joins_before_delete:
                    print(f"[GRAPH_PATCH] ✓ Removed join from graph by identity: {_lt}.{_lc}→{_rt}.{_rc}")
                else:
                    print(f"[GRAPH_PATCH] ⚠ join {_lt}.{_lc}→{_rt}.{_rc} not found in graph joins list — nothing removed")
            else:
                print(f"[GRAPH_PATCH] ⚠ join_id={old_id[:8] if old_id else '?'}... not found and no identity fields provided — nothing removed")

    else:
        print(f"[GRAPH_PATCH] ✗ Unknown operation: {operation}")
        logger.warning("[graph_patch] Unknown operation: %s", operation)
        return False

    # Recompute all derived sections
    joins = _recompute_is_best_for_pair(joins)
    graph["joins"] = joins
    graph["indexes"] = _rebuild_indexes(joins)
    graph["tables"] = _rebuild_table_join_refs(tables, joins)
    graph["components"] = connected_components(tables, joins)
    graph["statistics"] = _recompute_statistics(graph)

    joins_after = len(graph["joins"])
    stats = graph["statistics"].get("joins", {})
    print(f"[GRAPH_PATCH] Recomputed — joins_after={joins_after} (was {joins_before}), total_in_stats={stats.get('total','?')}, components={len(graph['components'])}")

    artifact.graph_data = json.dumps(graph)
    await db.commit()
    print(f"[GRAPH_PATCH] ✓ graph_data committed to kb_pipeline_artifacts (artifact_id={artifact.id})\n")

    logger.info(
        "[graph_patch] ✓ graph_data patched op=%s join_id=%s company=%s connection=%s",
        operation,
        target_id,
        company_code,
        connection_id,
    )
    return True
