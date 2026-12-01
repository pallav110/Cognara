"""Group-chat grounding helpers: fan-out retrieval, binding, join-path checks."""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

logger = logging.getLogger("nlsql.group_grounding")

_COL_NORM_RE = re.compile(r"[^a-z0-9]+")


def _norm_ident(value: str) -> str:
    return _COL_NORM_RE.sub("", (value or "").lower())


def _ident_tokens(value: str) -> List[str]:
    return [p for p in re.split(r"[_\s]+", (value or "").lower()) if p]


def _token_subset_match(field: str, needle: str) -> bool:
    """True when multi-token field is a compression of the slot phrase.

    ``preferred_channel`` covers ``preferred shopping channel``;
    single-token fields (``id``, ``name``) do not match longer phrases.
    """
    ftoks = _ident_tokens(field)
    ntoks = _ident_tokens(needle)
    return bool(ftoks) and len(ftoks) >= 2 and set(ftoks) <= set(ntoks)


_STATUS_LIKE_SUFFIXES = frozenset({"status", "tier", "type", "state", "level"})


def _slot_column_needles(slot: Any) -> List[str]:
    """Extract possible column names from an uncovered requirement slot."""
    if isinstance(slot, dict):
        status = str(slot.get("status") or "")
        hardness = str(slot.get("hardness") or "")
        raw = [
            slot.get("covered_column"),
            slot.get("normalized"),
            slot.get("column_hint"),
            slot.get("value"),
        ]
    else:
        status = str(getattr(slot, "status", "") or "")
        hardness = str(getattr(slot, "hardness", "") or "")
        raw = [
            getattr(slot, "covered_column", None),
            getattr(slot, "normalized", None),
            getattr(slot, "column_hint", None),
            getattr(slot, "value", None),
        ]
    if status not in {"uncovered", "blocked"}:
        return []
    if hardness and hardness != "hard":
        return []
    out: List[str] = []
    seen: Set[str] = set()
    for item in raw:
        text = str(item or "").strip()
        if not text:
            continue
        # Skip engine/dialect words that are not columns.
        if _norm_ident(text) in {"mysql", "mongodb", "mongo", "postgres", "postgresql"}:
            continue
        # Strip RHS from "col = value" filter strings.
        lhs = text
        if "=" in text:
            lhs = text.split("=", 1)[0].strip() or text
        for cand in (lhs, lhs.replace(" ", "_"), _norm_ident(lhs)):
            key = cand.lower()
            if key and key not in seen:
                seen.add(key)
                out.append(cand)
            # shipment_status → also try bare status (Mongo shipments.status).
            parts = [p for p in re.split(r"[_\s]+", cand.lower()) if p]
            if len(parts) >= 2 and parts[-1] in _STATUS_LIKE_SUFFIXES:
                suffix = parts[-1]
                if suffix not in seen:
                    seen.add(suffix)
                    out.append(suffix)
    return out


def _needle_table_prefix_tokens(needle: str) -> List[str]:
    """Table-name hints from compound needles like ``shipment_status``."""
    parts = [p for p in re.split(r"[_\s]+", (needle or "").lower()) if p]
    if len(parts) >= 2 and parts[-1] in _STATUS_LIKE_SUFFIXES:
        return parts[:-1]
    return []


def _find_schema_card_field(
    schema_card: Optional[Dict[str, Any]],
    needle: str,
    *,
    prefer_tokens: Optional[Sequence[str]] = None,
) -> Optional[Tuple[int, str, str, List[str]]]:
    """Return (connection_id, table, field, all_field_names) for a column needle.

    Compound needles like ``shipment_status`` match field ``status`` when the
    table name shares the prefix token — so ``orders.status`` loses to
    ``shipments.status``.
    """
    want = _norm_ident(needle)
    if not want or not schema_card:
        return None
    prefer = [str(t).lower() for t in (prefer_tokens or []) if str(t).strip()]
    if not prefer:
        prefer = _needle_table_prefix_tokens(needle)
    suffix = ""
    if prefer:
        parts = [p for p in re.split(r"[_\s]+", (needle or "").lower()) if p]
        if len(parts) >= 2 and parts[-1] in _STATUS_LIKE_SUFFIXES:
            suffix = parts[-1]
        elif want in _STATUS_LIKE_SUFFIXES:
            suffix = needle.lower()
    suffix_want = _norm_ident(suffix) if suffix else ""

    matches: List[Tuple[int, str, str, List[str], bool]] = []
    for member in schema_card.get("members") or []:
        try:
            cid = int(member.get("connection_id"))
        except (TypeError, ValueError):
            continue
        tables = member.get("tables") or {}
        for table_name, cols in tables.items():
            field_names: List[str] = []
            matched: Optional[str] = None
            soft = False
            tnorm = _norm_ident(str(table_name))
            table_prefers = bool(
                prefer and any(tok and (tok in tnorm or tnorm in tok) for tok in prefer)
            )
            for col in cols or []:
                if isinstance(col, dict):
                    fname = str(col.get("field") or col.get("name") or "").strip()
                else:
                    fname = str(col or "").strip()
                if not fname:
                    continue
                field_names.append(fname)
                fnorm = _norm_ident(fname)
                if fnorm == want or fname.lower() == needle.lower():
                    matched = fname
                    soft = False
                    break
                if matched is None and _token_subset_match(fname, needle):
                    matched = fname
                    soft = True
                if (
                    matched is None
                    and suffix_want
                    and table_prefers
                    and (fnorm == suffix_want or fname.lower() == suffix)
                ):
                    matched = fname
                    soft = True
            if matched:
                matches.append((cid, str(table_name), matched, field_names, soft))
    if not matches:
        return None
    # Exact field match first; among soft/exact, prefer table-prefix hits.
    exact = [m for m in matches if not m[4]]
    pool = exact or matches
    if prefer:
        preferred = [
            m for m in pool
            if any(tok and (tok in _norm_ident(m[1]) or _norm_ident(m[1]) in tok) for tok in prefer)
        ]
        if preferred:
            hit = preferred[0]
            return hit[0], hit[1], hit[2], hit[3]
    hit = pool[0]
    return hit[0], hit[1], hit[2], hit[3]


def apply_spice_dual_home_for_uncovered_slots(
    *,
    grounded_tables: Sequence[str],
    column_context: Dict[str, List[str]],
    join_conditions: List[Dict[str, str]],
    slots: Sequence[Any],
    schema_card: Optional[Dict[str, Any]],
    table_owner_hint: Dict[str, int],
) -> Dict[str, Any]:
    """Commit the other member's same-named table when an uncovered column lives there.

    Group fan-out collapses ``customers`` (MySQL) and ``customers`` (Mongo) onto one
    name. Spice needs both datasets when a hard slot (e.g. ``loyalty_tier``) exists
    only on the non-primary member. Adds ``c{id}_{table}`` + join edge + columns.
    """
    from services.connection_groups.spicepod import spice_dataset_name

    grounded = [str(t).strip() for t in (grounded_tables or []) if str(t).strip()]
    grounded_keys = {t.lower() for t in grounded}
    context = {k: list(v or []) for k, v in (column_context or {}).items()}
    joins = [dict(j) for j in (join_conditions or [])]
    hint = dict(table_owner_hint or {})
    added: List[str] = []

    if not schema_card or not slots:
        return {
            "grounded_tables": grounded,
            "column_context": context,
            "join_conditions": joins,
            "table_owner_hint": hint,
            "added_tables": added,
            "slots": list(slots or []),
        }

    def _mark_covered(slot: Any, table: str, column: str) -> None:
        if isinstance(slot, dict):
            slot["status"] = "covered"
            slot["covered_by"] = table
            slot["covered_column"] = column
        else:
            try:
                slot.status = "covered"
                slot.covered_by = table
                slot.covered_column = column
            except Exception:
                pass

    for slot in slots or []:
        needles = _slot_column_needles(slot)
        if not needles:
            continue
        # Compound first (shipment_status) so soft-match + table prefix win
        # before a bare ``status`` needle lands on orders.status.
        compound = [n for n in needles if "_" in n or " " in n]
        ordered_needles = [*compound, *[n for n in needles if n not in compound]]
        prefix_src = next((n for n in ordered_needles if _needle_table_prefix_tokens(n)), "")
        prefer = _needle_table_prefix_tokens(prefix_src) if prefix_src else []
        hit = None
        for needle in ordered_needles:
            hit = _find_schema_card_field(
                schema_card,
                needle,
                prefer_tokens=prefer or None,
            )
            if hit:
                break
        if not hit:
            continue
        cid, logical_table, field_name, field_names = hit
        logical_key = logical_table.lower()
        existing_owner = hint.get(logical_key)
        # Column already on a grounded home for this owner — just bind the slot.
        if (
            logical_key in grounded_keys
            and existing_owner == cid
            and field_name in (context.get(logical_table) or context.get(next(
                (g for g in grounded if g.lower() == logical_key), logical_table
            )) or [])
        ):
            home = next((g for g in grounded if g.lower() == logical_key), logical_table)
            _mark_covered(slot, home, field_name)
            # Bind column_hint so phase5/validator see shipments.status.
            if isinstance(slot, dict):
                slot["column_hint"] = field_name
            else:
                try:
                    slot.column_hint = field_name
                except Exception:
                    pass
            continue

        # Same logical name already committed under another connection → spice name.
        if logical_key in grounded_keys and existing_owner is not None and existing_owner != cid:
            spice_table = spice_dataset_name(cid, logical_table)
        elif logical_key not in grounded_keys:
            # Not committed yet; if another member also owns this name and is
            # already in the group catalog, prefer spice name whenever primary
            # owner hint disagrees.
            owners = table_to_connection_map(schema_card).get(logical_key) or set()
            if len(owners) > 1 and existing_owner is not None and existing_owner != cid:
                spice_table = spice_dataset_name(cid, logical_table)
            else:
                spice_table = logical_table
        else:
            # Grounded under unknown/same owner but column missing from context.
            spice_table = (
                spice_dataset_name(cid, logical_table)
                if existing_owner is not None and existing_owner != cid
                else logical_table
            )

        if spice_table.lower() not in grounded_keys:
            grounded.append(spice_table)
            grounded_keys.add(spice_table.lower())
            added.append(spice_table)
        hint[spice_table.lower()] = cid
        # Keep logical owner hint for the primary home if present.
        if logical_key not in hint and existing_owner is not None:
            hint[logical_key] = existing_owner

        cols = list(dict.fromkeys(field_names or [field_name]))
        prev_cols = context.get(spice_table) or []
        context[spice_table] = list(dict.fromkeys([*prev_cols, *cols]))
        _mark_covered(slot, spice_table, field_name)
        if isinstance(slot, dict):
            slot["column_hint"] = field_name
        else:
            try:
                slot.column_hint = field_name
            except Exception:
                pass

        # Inject cross-engine join from approved group edges when missing.
        has_join = any(
            {
                str(j.get("from_table") or "").lower(),
                str(j.get("to_table") or "").lower(),
            }
            == {spice_table.lower(), other.lower()}
            for j in joins
            for other in grounded
            if other.lower() != spice_table.lower()
        )
        if not has_join:
            for edge in approved_join_edges(schema_card):
                try:
                    left_cid = int(edge.get("from_connection_id"))
                    right_cid = int(edge.get("to_connection_id"))
                except (TypeError, ValueError):
                    continue
                left_table = str(edge.get("from_table") or "").strip()
                right_table = str(edge.get("to_table") or "").strip()
                left_col = str(edge.get("from_field") or "").strip()
                right_col = str(edge.get("to_field") or "").strip()
                if not (left_table and right_table and left_col and right_col):
                    continue

                def _resolve(cid_e: int, logical: str) -> Optional[str]:
                    if cid_e == cid and logical.lower() == logical_key:
                        return spice_table
                    # Prefer already-grounded logical name on that owner.
                    for g in grounded:
                        if g.lower() == logical.lower() and hint.get(g.lower()) in (None, cid_e):
                            return g
                        if g.lower() == spice_dataset_name(cid_e, logical).lower():
                            return g
                    if logical.lower() in grounded_keys:
                        return next(g for g in grounded if g.lower() == logical.lower())
                    return None

                a = _resolve(left_cid, left_table)
                b = _resolve(right_cid, right_table)
                if not a or not b:
                    continue
                if spice_table.lower() not in {a.lower(), b.lower()}:
                    continue
                joins.append(
                    {
                        "from_table": a,
                        "from_col": left_col,
                        "to_table": b,
                        "to_col": right_col,
                    }
                )
                break

        logger.info(
            "[group_grounding] spice dual-home added table=%s connection_id=%s "
            "field=%s for uncovered slot",
            spice_table,
            cid,
            field_name,
        )

    return {
        "grounded_tables": grounded,
        "column_context": context,
        "join_conditions": joins,
        "table_owner_hint": hint,
        "added_tables": added,
        "slots": list(slots or []),
    }


def member_connection_ids(schema_card: Optional[Dict[str, Any]]) -> List[int]:
    if not schema_card:
        return []
    out: List[int] = []
    for m in schema_card.get("members") or []:
        try:
            cid = int(m.get("connection_id"))
        except (TypeError, ValueError):
            continue
        if cid not in out:
            out.append(cid)
    return out


def approved_join_edges(schema_card: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not schema_card:
        return []
    return [
        e
        for e in (schema_card.get("join_edges") or [])
        if str(e.get("status") or "") in ("auto_approved", "user_confirmed")
    ]


def table_to_connection_map(schema_card: Optional[Dict[str, Any]]) -> Dict[str, Set[int]]:
    """Lowercase table/collection name → set of connection_ids that own it."""
    mapping: Dict[str, Set[int]] = defaultdict(set)
    if not schema_card:
        return mapping
    for m in schema_card.get("members") or []:
        try:
            cid = int(m.get("connection_id"))
        except (TypeError, ValueError):
            continue
        for table_name in (m.get("tables") or {}).keys():
            key = str(table_name or "").strip().lower()
            if key:
                mapping[key].add(cid)
        # also engine label as soft namespace
    return mapping


def resolve_grounded_bindings(
    grounded_tables: Sequence[Any],
    *,
    schema_card: Optional[Dict[str, Any]],
    fallback_connection_id: Any = None,
    preexisting_bindings: Optional[Sequence[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Attach connection_id to each *committed* grounded table name.

    Preexisting retrieval hits are only kept when their table is in
    ``grounded_tables``. Candidate/fan-out rows on other connections must not
    inflate ``grounded_connection_ids`` or force multi_hop.
    """
    bindings: List[Dict[str, Any]] = []
    seen: Set[tuple] = set()

    grounded_keys: Set[str] = set()
    for item in grounded_tables or []:
        if isinstance(item, dict):
            name = str(item.get("table") or item.get("name") or "").strip()
        else:
            name = str(item or "").strip()
        if name:
            grounded_keys.add(name.lower())

    table_map = table_to_connection_map(schema_card)
    engine_by_conn = {
        int(m["connection_id"]): m.get("engine")
        for m in (schema_card or {}).get("members") or []
        if m.get("connection_id") is not None
    }

    for row in preexisting_bindings or []:
        if not isinstance(row, dict):
            continue
        table = str(row.get("table") or "").strip()
        if not table or table.lower() not in grounded_keys:
            continue
        try:
            cid = int(row.get("connection_id"))
        except (TypeError, ValueError):
            continue
        key = (table.lower(), cid)
        if key in seen:
            continue
        seen.add(key)
        bindings.append(
            {
                "table": table,
                "connection_id": cid,
                "engine": row.get("engine") or engine_by_conn.get(cid),
            }
        )

    fallback: Optional[int] = None
    try:
        if fallback_connection_id is not None and str(fallback_connection_id).strip():
            fallback = int(fallback_connection_id)
    except (TypeError, ValueError):
        fallback = None

    for item in grounded_tables or []:
        if isinstance(item, dict):
            table = str(item.get("table") or item.get("name") or "").strip()
            raw_cid = item.get("connection_id")
        else:
            table = str(item or "").strip()
            raw_cid = None
        if not table:
            continue

        # Already bound from filtered preexisting tags — keep that owner only.
        if any(t == table.lower() for t, _cid in seen):
            continue

        candidate_ids: List[int] = []
        if raw_cid is not None:
            try:
                candidate_ids = [int(raw_cid)]
            except (TypeError, ValueError):
                candidate_ids = []
        if not candidate_ids:
            candidate_ids = sorted(table_map.get(table.lower()) or [])
        if not candidate_ids and fallback is not None:
            candidate_ids = [fallback]

        # One owner per grounded table for mode routing. Prefer first mapped id.
        for cid in candidate_ids[:1]:
            key = (table.lower(), cid)
            if key in seen:
                continue
            seen.add(key)
            engine = item.get("engine") if isinstance(item, dict) else None
            bindings.append(
                {
                    "table": table,
                    "connection_id": cid,
                    "engine": engine if engine is not None else engine_by_conn.get(cid),
                }
            )

    return bindings


def grounded_connection_ids_from_bindings(
    bindings: Sequence[Dict[str, Any]],
) -> List[int]:
    ids: List[int] = []
    for row in bindings or []:
        try:
            cid = int(row.get("connection_id"))
        except (TypeError, ValueError):
            continue
        if cid not in ids:
            ids.append(cid)
    return ids


def has_approved_join_path(
    connection_ids: Sequence[int],
    schema_card: Optional[Dict[str, Any]],
) -> bool:
    """True if approved join edges connect all given connection ids (undirected)."""
    ids = sorted({int(c) for c in connection_ids})
    if len(ids) <= 1:
        return True
    edges = approved_join_edges(schema_card)
    if not edges:
        return False

    adj: Dict[int, Set[int]] = defaultdict(set)
    for e in edges:
        try:
            a = int(e.get("from_connection_id"))
            b = int(e.get("to_connection_id"))
        except (TypeError, ValueError):
            continue
        adj[a].add(b)
        adj[b].add(a)

    start = ids[0]
    seen: Set[int] = {start}
    stack = [start]
    while stack:
        cur = stack.pop()
        for nxt in adj.get(cur, ()):
            if nxt in ids and nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return all(i in seen for i in ids)


def pick_join_edge_between(
    a: int,
    b: int,
    schema_card: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    for e in approved_join_edges(schema_card):
        try:
            fr = int(e.get("from_connection_id"))
            to = int(e.get("to_connection_id"))
        except (TypeError, ValueError):
            continue
        if {fr, to} == {int(a), int(b)}:
            return e
    return None


def apply_group_post_grounding(state: Dict[str, Any]) -> Dict[str, Any]:
    """After group grounding: pin single member or mark multi_hop / join-blocked.

    Safe to call only when ``group_id`` is set. Returns a partial state update.
    """
    if not state.get("group_id"):
        return {}

    grounded_ids = list(state.get("grounded_connection_ids") or [])
    schema_card = state.get("group_schema_card") or {}
    member_ids = list(state.get("group_member_connection_ids") or [])

    # Spice federation: always run multi-member groups through federated SQL,
    # even when KB grounding only hit one member or join edges are unapproved.
    if _spice_group_federation_enabled():
        spice_members = member_connection_ids(schema_card) or [
            int(x) for x in member_ids if str(x).isdigit() or isinstance(x, int)
        ]
        if len(spice_members) >= 2:
            return {
                "group_execution_mode": "multi_hop",
                "group_join_blocked": None,
                # Cross-engine joins are not in the single-DB governed graph;
                # Spice executes the federated SQL the planner emits.
                "skip_join_guardrail": True,
                "join_planning_failed": False,
            }

    if len(grounded_ids) <= 1:
        pinned = grounded_ids[0] if grounded_ids else None
        if pinned is None and member_ids:
            try:
                pinned = int(member_ids[0])
            except (TypeError, ValueError):
                pinned = None
        out: Dict[str, Any] = {
            "group_execution_mode": "single",
            "group_join_blocked": None,
        }
        if pinned is not None:
            out["connection_id"] = str(pinned)
        return out

    if has_approved_join_path(grounded_ids, schema_card):
        return {
            "group_execution_mode": "multi_hop",
            "group_join_blocked": None,
        }

    msg = (
        "I found relevant tables on more than one database in this group, but there is "
        "no approved join key connecting them. Confirm a join key in Connection Groups, "
        "or ask about one source at a time."
    )
    return {
        "group_execution_mode": "multi_hop",
        "group_join_blocked": {"code": "NO_JOIN_PATH", "message": msg},
        "final_response": msg,
        "generated_sql": "",
        "hop_plan": [],
    }


def _spice_group_federation_enabled() -> bool:
    try:
        from services.spice_client import spice_enabled

        return spice_enabled()
    except Exception:
        return False


def route_group_after_grounding(state: Dict[str, Any]) -> Optional[str]:
    """Return supervisor route label for group chat after grounding, or None if not a group run."""
    if not state.get("group_id"):
        return None
    mode = state.get("group_execution_mode")
    blocked = state.get("group_join_blocked") or {}
    if blocked and str(blocked.get("code") or "") == "NO_JOIN_PATH":
        return "end"
    if mode == "multi_hop":
        # Spice path: one federated SQL via normal planner (not hop planner).
        if _spice_group_federation_enabled():
            return "planner"
        return "group_hop_planner"
    return "planner"


def route_outer_after_supervisor_group(state: Dict[str, Any]) -> Optional[str]:
    """Outer-graph group branch after supervisor: multi-hop executer or None."""
    if (
        state.get("group_execution_mode") == "multi_hop"
        and state.get("hop_plan")
        and not state.get("group_join_blocked")
    ):
        # Spice takes validator → executer with generated_sql; skip hop executer.
        if _spice_group_federation_enabled():
            return None
        return "group_hop_executer"
    return None


def tag_kb_rows(
    rows: Iterable[Dict[str, Any]],
    *,
    connection_id: int,
    engine: Optional[str] = None,
) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        tagged = dict(row)
        tagged["connection_id"] = int(connection_id)
        if engine:
            tagged["engine"] = engine
        out.append(tagged)
    return out


def merge_scored_rows(row_lists: Sequence[Sequence[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Merge fan-out KB rows; keep best score per (connection_id, table, column)."""
    best: Dict[tuple, Dict[str, Any]] = {}
    for rows in row_lists:
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            table = str(row.get("table") or "").lower()
            column = str(row.get("column") or row.get("name") or "").lower()
            try:
                cid = int(row.get("connection_id"))
            except (TypeError, ValueError):
                cid = -1
            key = (cid, table, column)
            score = float(row.get("score") or 0.0)
            prev = best.get(key)
            if prev is None or score > float(prev.get("score") or 0.0):
                best[key] = row
    return sorted(best.values(), key=lambda r: -float(r.get("score") or 0.0))
