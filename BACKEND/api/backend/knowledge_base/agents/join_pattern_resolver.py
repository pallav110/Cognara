"""
Deterministic Maven-style join extraction — Pattern 1 (direct_key) and Pattern 3 (shared_pointer).

Pattern 1: child.stem_fk → parent.stem_id
Pattern 3: t1.shared_fk = t2.shared_fk (sibling / same parent id column)
"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Any, Callable, Dict, List, Optional, Set, Tuple  # Callable used by skip_table_fn

from knowledge_base.models.schema_contract import make_column_id

JOIN_PATTERN_DIRECT_KEY = "direct_key"
JOIN_PATTERN_SHARED_POINTER = "shared_pointer"

P1_CONFIDENCE = 0.90
P3_CONFIDENCE = 0.88

# Pattern 2 role pointers — no P1/P3 in this phase (avoid invalid parent guesses).
PATTERN2_EXCLUDE_COLUMNS: frozenset[str] = frozenset({
    "sales_rep_fk",
    "bill_to_contact_fk",
    "team_lead_fk",
    "contact_fk",
    "csr_fk",
    "ship_to_contact_fk",
    "vendor_contact_fk",
})

# stem (from *_fk) → parent table when table name ≠ stem pluralization
STEM_PARENT_TABLE_ALIASES: Dict[str, str] = {
    "group_type": "subgroup_types",
    "user": "oauth_users",
}

# Shared-pointer columns that are not named *_fk
SHARED_POINTER_EXTRA_COLUMNS: frozenset[str] = frozenset({
    "job_fk",
})

_FK_COLUMN_RE = re.compile(r"^.+_fk$", re.IGNORECASE)


def _plural_stems(stem: str) -> Set[str]:
    s = stem.lower().strip()
    out = {s}
    if s.endswith("y") and len(s) > 1:
        out.add(s[:-1] + "ies")
    if not s.endswith("s"):
        out.add(s + "s")
    if s.endswith("s") and not s.endswith("ss"):
        out.add(s[:-1])
    return out


def _table_name_match_score(stem: str, table_name: str) -> int:
    tn = table_name.lower()
    stems = _plural_stems(stem)
    if tn in stems:
        return 100
    if "_" in tn:
        last = tn.rsplit("_", 1)[-1]
        if last in stems:
            return 85
        last_singular = last.rstrip("s") if last.endswith("s") and len(last) > 1 else last
        if last_singular in stems or last in stems:
            return 80
    for st in stems:
        if tn.endswith(f"_{st}") or tn == st:
            return 75
    return 0


def build_pk_registry(
    tables: List[Dict[str, Any]],
    col_type_lookup: Dict[str, str],
    skip_table_fn: Optional[Callable[[str], bool]] = None,
) -> List[Dict[str, Any]]:
    registry: List[Dict[str, Any]] = []
    for t in tables:
        tname = t["table_name"]
        if skip_table_fn and skip_table_fn(tname):
            continue
        pk_list = [p.lower() for p in t.get("primary_key", [])]
        pk_src = t.get("pk_source", "inferred")
        for c in t.get("columns", []):
            cname = c["name"]
            cname_lo = cname.lower()
            is_pk = cname_lo in pk_list or bool(
                c.get("primary_key") or c.get("is_primary") or c.get("is_primary_key")
            )
            is_uniq = bool(c.get("is_unique"))
            if not (is_pk or is_uniq):
                continue
            cdtype = c.get("type") or c.get("datatype") or col_type_lookup.get(
                make_column_id(tname, cname), "unknown"
            )
            registry.append({
                "table": tname,
                "column": cname,
                "datatype": cdtype,
                "is_primary": is_pk,
                "pk_source": pk_src if is_pk else "inferred",
            })
    return registry


def resolve_p1_parent(
    stem: str,
    pk_registry: List[Dict[str, Any]],
    tables: List[Dict[str, Any]],
) -> Optional[Tuple[str, str]]:
    """Return (parent_table, parent_column) or None if ambiguous / missing."""
    stem_lo = stem.lower().strip()
    if not stem_lo:
        return None

    expected_col = f"{stem_lo}_id"
    alias_table = STEM_PARENT_TABLE_ALIASES.get(stem_lo)

    candidates: List[Tuple[int, int, str, str]] = []
    for entry in pk_registry:
        if entry["column"].lower() != expected_col:
            continue
        rt = entry["table"]
        if alias_table and rt.lower() != alias_table.lower():
            if _table_name_match_score(stem_lo, rt) < 50:
                continue
        score = _table_name_match_score(stem_lo, rt)
        if alias_table and rt.lower() == alias_table.lower():
            score = max(score, 110)
        if score <= 0 and not alias_table:
            score = 10
        pk_bonus = 10 if entry.get("is_primary") else 0
        candidates.append((score + pk_bonus, len(rt), rt, entry["column"]))

    if not candidates:
        return None

    candidates.sort(key=lambda x: (-x[0], x[1]))
    best_score = candidates[0][0]
    top = [c for c in candidates if c[0] == best_score]
    if len(top) > 1:
        return None
    return top[0][2], top[0][3]


def extract_pattern1_edges(
    columns: List[Dict[str, Any]],
    tables: List[Dict[str, Any]],
    *,
    skip_table_fn: Callable[[str], bool],
    is_flag_column_fn: Callable[[str, str], bool],
    types_compatible_fn: Callable[[str, str], bool],
    make_rel_fn: Callable[..., Dict[str, Any]],
    ddl_constrained_cols: Set[Tuple[str, str]],
    seen_pair_ids: Set[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Returns (relationships, gap_records).
    gap_records: {table, column, stem, reason}
    """
    col_type_lookup: Dict[str, str] = {
        c["column_id"]: c.get("datatype", c.get("type", "unknown")) for c in columns
    }
    pk_registry = build_pk_registry(tables, col_type_lookup, skip_table_fn=skip_table_fn)
    table_map = {t["table_name"].lower(): t for t in tables}

    edges: List[Dict[str, Any]] = []
    gaps: List[Dict[str, Any]] = []

    for col in columns:
        col_name = col["column"]
        lt = col["table"]
        col_lo = col_name.lower()
        if not col_lo.endswith("_fk"):
            continue
        if col_lo in PATTERN2_EXCLUDE_COLUMNS:
            continue
        if skip_table_fn(lt):
            continue

        col_id = make_column_id(lt, col_name)
        lc_dtype = col_type_lookup.get(col_id, "unknown")
        if is_flag_column_fn(col_name, lc_dtype):
            continue

        lt_tbl = table_map.get(lt.lower(), {})
        lt_pks = [p.lower() for p in lt_tbl.get("primary_key", [])]
        if (
            col.get("is_primary")
            or col.get("is_primary_key")
            or col_lo in lt_pks
            or col.get("is_auto_increment")
        ):
            continue

        if (lt.lower(), col_lo) in ddl_constrained_cols:
            continue

        stem = col_lo[:-3]
        if not stem:
            gaps.append({
                "table": lt, "column": col_name, "stem": stem,
                "reason": "empty_stem_after_fk_suffix",
            })
            continue

        resolved = resolve_p1_parent(stem, pk_registry, tables)
        if not resolved:
            gaps.append({
                "table": lt, "column": col_name, "stem": stem,
                "reason": "no_unique_parent_or_ambiguous_target",
            })
            continue

        rt, rc = resolved
        rdt = None
        for c in table_map.get(rt.lower(), {}).get("columns", []):
            if c["name"].lower() == rc.lower():
                rdt = c.get("type") or c.get("datatype") or "unknown"
                break
        if rdt and not types_compatible_fn(lc_dtype, rdt):
            gaps.append({
                "table": lt, "column": col_name, "stem": stem,
                "reason": f"type_incompatible_with_{rt}.{rc}",
            })
            continue

        rel = make_rel_fn(
            lt, col_name, rt, rc,
            origin="heuristic",
            edge_type="INFERRED",
            confidence=P1_CONFIDENCE,
            reason=f"pattern1_direct_key: {col_name} → {rt}.{rc}",
            flagged=False,
            join_pattern=JOIN_PATTERN_DIRECT_KEY,
        )
        pid = rel["column_pair_id"]
        if pid in seen_pair_ids:
            continue
        seen_pair_ids.add(pid)
        edges.append(rel)

    return edges, gaps


def _is_shared_pointer_column(col_lo: str) -> bool:
    if col_lo in PATTERN2_EXCLUDE_COLUMNS:
        return False
    if col_lo in SHARED_POINTER_EXTRA_COLUMNS:
        return True
    return bool(_FK_COLUMN_RE.match(col_lo))


def extract_pattern3_edges(
    columns: List[Dict[str, Any]],
    *,
    skip_table_fn: Callable[[str], bool],
    is_flag_column_fn: Callable[[str, str], bool],
    types_compatible_fn: Callable[[str, str], bool],
    make_rel_fn: Callable[..., Dict[str, Any]],
    seen_pair_ids: Set[str],
) -> List[Dict[str, Any]]:
    by_name: Dict[str, List[Tuple[str, str, str]]] = defaultdict(list)
    for col in columns:
        col_name = col["column"]
        col_lo = col_name.lower()
        lt = col["table"]
        if not _is_shared_pointer_column(col_lo):
            continue
        if skip_table_fn(lt):
            continue
        col_id = col.get("column_id") or make_column_id(lt, col_name)
        dtype = col.get("datatype", col.get("type", "unknown"))
        if is_flag_column_fn(col_name, dtype):
            continue
        by_name[col_lo].append((lt, col_name, dtype))

    edges: List[Dict[str, Any]] = []
    for col_lo, occurrences in by_name.items():
        if len(occurrences) < 2:
            continue
        for i in range(len(occurrences)):
            for j in range(i + 1, len(occurrences)):
                t1, c1, dt1 = occurrences[i]
                t2, c2, dt2 = occurrences[j]
                if t1.lower() == t2.lower():
                    continue
                if not types_compatible_fn(dt1, dt2):
                    continue
                rel = make_rel_fn(
                    t1, c1, t2, c2,
                    origin="heuristic",
                    edge_type="INFERRED",
                    confidence=P3_CONFIDENCE,
                    reason=f"pattern3_shared_pointer: same column '{c1}' on both tables",
                    flagged=False,
                    join_pattern=JOIN_PATTERN_SHARED_POINTER,
                )
                pid = rel["column_pair_id"]
                if pid in seen_pair_ids:
                    continue
                seen_pair_ids.add(pid)
                edges.append(rel)
    return edges
