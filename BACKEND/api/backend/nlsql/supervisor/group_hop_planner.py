"""Group multi-hop planner — constrained LLM hop plan over approved join edges."""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, List, Optional

from langchain_core.callbacks.manager import adispatch_custom_event

from nlsql.group_grounding import approved_join_edges, pick_join_edge_between
from nlsql.state import NLSQLState

_log = logging.getLogger("nlsql.supervisor.group_hop_planner")

_HOP_PLAN_PROMPT = """You plan cross-database retrieval hops for a connection group.

Rules:
- Each hop queries EXACTLY ONE connection_id.
- Only use tables listed for that connection.
- Cross-connection linkage MUST use an approved join edge (cite edge fields).
- Never invent join keys. Never emit one SQL spanning two connections.
- Max 2 hops.
- Prefer: filter/aggregate on the "parent" side first when possible, then fetch children via IN keys — or the reverse if the question starts from child facts.

Return ONLY valid JSON:
{{
  "hops": [
    {{
      "connection_id": <int>,
      "engine": "<mysql|postgresql|mongodb|...>",
      "intent": "<short description>",
      "tables": ["t1"],
      "key_field": "<field to collect for next hop, or null on last hop>",
      "sql_or_query": "<SQL for SQL engines, or a short Mongo find description>"
    }}
  ],
  "join_edge": {{
    "from_connection_id": <int>,
    "from_table": "...",
    "from_field": "...",
    "to_connection_id": <int>,
    "to_table": "...",
    "to_field": "..."
  }},
  "rationale": "<one sentence>"
}}

Question: {query}

Grounded tables (tagged):
{bindings_json}

Approved join edges:
{edges_json}

Member engines/tables:
{members_json}
"""


def _extract_json(text: str) -> Optional[dict]:
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{[\s\S]*\}", raw)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None


def _fallback_hop_plan(
    *,
    query: str,
    bindings: List[Dict[str, Any]],
    schema_card: Dict[str, Any],
    grounded_connection_ids: List[int],
) -> Optional[Dict[str, Any]]:
    """Deterministic 2-hop skeleton when LLM fails."""
    if len(grounded_connection_ids) < 2:
        return None
    a, b = grounded_connection_ids[0], grounded_connection_ids[1]
    edge = pick_join_edge_between(a, b, schema_card)
    if not edge:
        return None

    tables_by_conn: Dict[int, List[str]] = {}
    for row in bindings:
        try:
            cid = int(row.get("connection_id"))
        except (TypeError, ValueError):
            continue
        tables_by_conn.setdefault(cid, []).append(str(row.get("table")))

    engine_by_conn = {
        int(m["connection_id"]): str(m.get("engine") or "mysql")
        for m in (schema_card.get("members") or [])
        if m.get("connection_id") is not None
    }

    fr = int(edge["from_connection_id"])
    to = int(edge["to_connection_id"])
    # Hop1: parent (to), Hop2: child (from) filtered by keys — typical FK direction
    hop1_conn, hop2_conn = to, fr
    hop1_table = edge["to_table"]
    hop2_table = edge["from_table"]
    hop1_key = edge["to_field"]
    hop2_key = edge["from_field"]

    # Prefer grounded tables if present
    if hop1_table not in (tables_by_conn.get(hop1_conn) or [hop1_table]):
        grounded_for_1 = tables_by_conn.get(hop1_conn) or [hop1_table]
        hop1_table = grounded_for_1[0]
    if hop2_table not in (tables_by_conn.get(hop2_conn) or [hop2_table]):
        grounded_for_2 = tables_by_conn.get(hop2_conn) or [hop2_table]
        hop2_table = grounded_for_2[0]

    eng1 = engine_by_conn.get(hop1_conn, "mysql")
    eng2 = engine_by_conn.get(hop2_conn, "mysql")

    def _sql(engine: str, table: str, key: str, *, filter_in: bool) -> str:
        if str(engine).lower() in {"mongodb", "mongo"}:
            if filter_in:
                return f'find on {table} where {key} in $KEYS'
            return f"find on {table} project {key}"
        if filter_in:
            return f'SELECT * FROM {table} WHERE {key} IN ({{keys}})'
        return f"SELECT {key}, * FROM {table} LIMIT 500"

    return {
        "hops": [
            {
                "connection_id": hop1_conn,
                "engine": eng1,
                "intent": "Collect join keys",
                "tables": [hop1_table],
                "key_field": hop1_key,
                "sql_or_query": _sql(eng1, hop1_table, hop1_key, filter_in=False),
            },
            {
                "connection_id": hop2_conn,
                "engine": eng2,
                "intent": "Fetch related rows via approved join key",
                "tables": [hop2_table],
                "key_field": hop2_key,
                "sql_or_query": _sql(eng2, hop2_table, hop2_key, filter_in=True),
            },
        ],
        "join_edge": edge,
        "rationale": "Deterministic two-hop plan along approved join edge",
    }


async def group_hop_planner_node(state: NLSQLState) -> dict:
    query = state.get("query") or ""
    schema_card = state.get("group_schema_card") or {}
    bindings = list(state.get("grounded_table_bindings") or [])
    grounded_ids = list(state.get("grounded_connection_ids") or [])

    await adispatch_custom_event(
        "group_hop_plan_start",
        {
            "message": "Planning cross-source hops…",
            "connection_ids": grounded_ids,
        },
    )

    edges = approved_join_edges(schema_card)
    members_brief = [
        {
            "connection_id": m.get("connection_id"),
            "engine": m.get("engine"),
            "tables": list((m.get("tables") or {}).keys())[:40],
        }
        for m in (schema_card.get("members") or [])
    ]

    plan: Optional[Dict[str, Any]] = None
    try:
        from services.llm_provider import get_llm

        llm = get_llm()
        prompt = _HOP_PLAN_PROMPT.format(
            query=query,
            bindings_json=json.dumps(bindings, default=str)[:4000],
            edges_json=json.dumps(edges, default=str)[:4000],
            members_json=json.dumps(members_brief, default=str)[:4000],
        )
        resp = await llm.ainvoke(
            [
                {"role": "system", "content": "You are a careful multi-database query planner."},
                {"role": "user", "content": prompt},
            ]
        )
        plan = _extract_json(getattr(resp, "content", "") or "")
    except Exception as exc:
        _log.warning("[group_hop_planner] LLM plan failed: %s", exc)
        plan = None

    if not plan or not isinstance(plan.get("hops"), list) or len(plan.get("hops") or []) < 1:
        plan = _fallback_hop_plan(
            query=query,
            bindings=bindings,
            schema_card=schema_card,
            grounded_connection_ids=grounded_ids,
        )

    if not plan:
        msg = (
            "I found tables on more than one database in this group, but could not "
            "build a safe hop plan. Confirm a join key or rephrase to one source."
        )
        await adispatch_custom_event(
            "group_hop_plan_blocked",
            {"message": msg},
        )
        return {
            "group_execution_mode": "multi_hop",
            "hop_plan": [],
            "group_join_blocked": {"code": "HOP_PLAN_FAILED", "message": msg},
            "final_response": msg,
            "generated_sql": "",
        }

    # Only members the planner was allowed to see, and only the ones that
    # were actually grounded for this question. An LLM hop to an ungrounded
    # (or revoked) member used to execute as if it were part of the answer.
    member_ids = {
        int(m.get("connection_id"))
        for m in (schema_card.get("members") or [])
        if m.get("connection_id") is not None
    }
    allowed_ids = {int(x) for x in grounded_ids} if grounded_ids else set(member_ids)
    if member_ids:
        allowed_ids &= member_ids
    hops = []
    for hop in plan.get("hops") or []:
        try:
            cid = int(hop.get("connection_id"))
        except (TypeError, ValueError):
            continue
        if allowed_ids and cid not in allowed_ids:
            continue
        hops.append(hop)
    hops = hops[:2]
    plan["hops"] = hops

    if len(hops) < 1:
        msg = "Could not build a valid multi-source hop plan for this question."
        return {
            "group_execution_mode": "multi_hop",
            "hop_plan": [],
            "group_join_blocked": {"code": "HOP_PLAN_INVALID", "message": msg},
            "final_response": msg,
            "generated_sql": "",
        }

    await adispatch_custom_event(
        "group_hop_plan_ready",
        {
            "message": f"Planned {len(hops)} hop(s) across sources",
            "hops": [
                {
                    "connection_id": h.get("connection_id"),
                    "engine": h.get("engine"),
                    "intent": h.get("intent"),
                }
                for h in hops
            ],
        },
    )

    # Seed generated_sql with hop1 for visibility / single-path fallbacks
    first_sql = str((hops[0] or {}).get("sql_or_query") or "")

    # If planner only needs one member connection, demote to single-path.
    hop_cids: list[int] = []
    for h in hops:
        try:
            hop_cids.append(int(h.get("connection_id")))
        except (TypeError, ValueError):
            continue
    distinct_hop_cids = sorted(set(hop_cids))
    if len(distinct_hop_cids) <= 1:
        pinned = distinct_hop_cids[0] if distinct_hop_cids else None
        out: dict = {
            "group_execution_mode": "single",
            "hop_plan": [],
            "group_join_blocked": None,
            "generated_sql": first_sql if "select" in first_sql.lower() else "",
            "grounded_connection_ids": distinct_hop_cids,
            "assembled_context": {
                **(state.get("assembled_context") or {}),
                "group_hop_plan": None,
                "group_join_edge": None,
                "grounded_table_bindings": [
                    b for b in bindings
                    if pinned is None or int(b.get("connection_id") or -1) == pinned
                ],
            },
            "plan_approved": True,
        }
        if pinned is not None:
            out["connection_id"] = str(pinned)
        return out

    return {
        "group_execution_mode": "multi_hop",
        "hop_plan": hops,
        "group_join_blocked": None,
        "generated_sql": first_sql if "select" in first_sql.lower() else "",
        "assembled_context": {
            **(state.get("assembled_context") or {}),
            "group_hop_plan": plan,
            "group_join_edge": plan.get("join_edge"),
            "grounded_table_bindings": bindings,
        },
        "plan_approved": True,
    }
