"""Execute a 2-hop group plan: query A → keys → query B → merge."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Dict, List, Optional, Sequence

from langchain_core.callbacks.manager import adispatch_custom_event
from sqlalchemy import text

from core.connection_pool import connection_pool
from nlsql.state import NLSQLState
from services.sql_postprocess import postprocess_sql
from utils.report_helpers import convert_decimals_for_json

_log = logging.getLogger("nlsql.post_graph.group_hop_executer")


def _pool_for(connection_id: Any):
    """Return (connection_id_int, sqlalchemy_engine_or_mongo_client).

    ``connection_pool.pools`` stores shared_entry dicts ``{"pool": engine, "type": ...}``.
    Callers must use the unwrapped engine — never ``shared_entry.connect()``.
    """
    try:
        cid = int(connection_id)
    except (TypeError, ValueError):
        return None, None
    entry = connection_pool.pools.get(cid)
    if entry is None:
        return cid, None
    if isinstance(entry, dict):
        return cid, entry.get("pool")
    return cid, entry


def _pool_type(connection_id: Any) -> Optional[str]:
    try:
        cid = int(connection_id)
    except (TypeError, ValueError):
        return None
    entry = connection_pool.pools.get(cid)
    if isinstance(entry, dict):
        return str(entry.get("type") or "") or None
    return None


def _extract_keys(rows: Sequence[Dict[str, Any]], key_field: str) -> List[Any]:
    if not key_field:
        return []
    keys: List[Any] = []
    seen = set()
    # try exact then case-insensitive
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        if key_field in row:
            val = row[key_field]
        else:
            val = None
            for k, v in row.items():
                if str(k).lower() == key_field.lower():
                    val = v
                    break
        if val is None:
            continue
        marker = str(val)
        if marker in seen:
            continue
        seen.add(marker)
        keys.append(val)
    return keys[:2000]


def _inject_keys_sql(sql: str, keys: Sequence[Any]) -> str:
    """Legacy path: render `{keys}` inline.

    Kept for callers that need a plain string. New code should use
    `_build_keys_params` and bind the values as parameters -- these keys come
    from a *different* connection's result set, so inlining them lets data
    from one source inject SQL into another.
    """
    text = sql or ""
    if "{keys}" in text:
        if not keys:
            return text.replace("{keys}", "NULL")
        rendered = ", ".join(
            f"'{k}'" if isinstance(k, str) else str(k) for k in keys
        )
        return text.replace("{keys}", rendered)
    # If template used IN ($KEYS) style already filled elsewhere
    return text


def _build_keys_params(
    sql: str, keys: Sequence[Any]
) -> tuple[str, Dict[str, Any]]:
    """Replace `{keys}` with a bound-parameter list.

    Returns `(sql_with_placeholders, params)`. The values are never
    interpolated into the statement, so a key containing a quote (or a whole
    SQL fragment) cannot change the query.
    """
    statement = sql or ""
    if "{keys}" not in statement:
        return statement, {}
    if not keys:
        return statement.replace("{keys}", "NULL"), {}
    names = [f"hopkey_{i}" for i in range(len(keys))]
    placeholders = ", ".join(f":{name}" for name in names)
    params: Dict[str, Any] = {name: value for name, value in zip(names, keys)}
    return statement.replace("{keys}", placeholders), params


async def _run_sql(
    engine, sql: str, params: Optional[Dict[str, Any]] = None
) -> List[Dict[str, Any]]:
    if engine is None:
        raise RuntimeError("No SQL engine for hop")
    if isinstance(engine, dict):
        engine = engine.get("pool")
    if engine is None or not hasattr(engine, "connect"):
        raise RuntimeError(f"Invalid SQL engine type={type(engine)!r}")

    sql = postprocess_sql(sql) if sql else sql

    def _sync() -> List[Dict[str, Any]]:
        with engine.connect() as conn:
            result = conn.execute(text(sql), params or {})
            rows = result.mappings().all()
            return [convert_decimals_for_json(dict(r)) for r in rows]

    return await asyncio.to_thread(_sync)


async def _run_mongo(client, query_desc: str, key_field: str, keys: Optional[Sequence[Any]]) -> List[Dict[str, Any]]:
    """Best-effort mongo hop using pool client; expects 'find on <coll> ...' description."""
    if isinstance(client, dict):
        client = client.get("pool")
    if client is None:
        _log.warning("[group_hop_exec] no mongo client")
        return []

    db = None
    try:
        if hasattr(client, "get_default_database"):
            try:
                db = client.get_default_database()
            except Exception:
                db = None
        if db is None and hasattr(client, "list_collection_names"):
            db = client
    except Exception:
        db = client

    m = re.search(r"find on\s+([A-Za-z0-9_]+)", query_desc or "", re.I)
    coll_name = m.group(1) if m else None
    if not coll_name or db is None:
        _log.warning("[group_hop_exec] cannot resolve mongo collection from %r", query_desc)
        return []

    coll = db[coll_name]
    filt: Dict[str, Any] = {}
    if keys is not None and key_field:
        filt[key_field] = {"$in": list(keys)}

    def _sync() -> List[Dict[str, Any]]:
        out = []
        for doc in coll.find(filt).limit(500):
            if isinstance(doc, dict) and "_id" in doc:
                doc = dict(doc)
                doc["_id"] = str(doc["_id"])
            out.append(convert_decimals_for_json(doc if isinstance(doc, dict) else {"value": doc}))
        return out

    return await asyncio.to_thread(_sync)


def _merge_frames(
    left: Sequence[Dict[str, Any]],
    right: Sequence[Dict[str, Any]],
    *,
    left_key: str,
    right_key: str,
) -> List[Dict[str, Any]]:
    if not left:
        return list(right or [])
    if not right:
        return list(left or [])

    index: Dict[str, List[Dict[str, Any]]] = {}
    for row in right:
        val = None
        if right_key in row:
            val = row[right_key]
        else:
            for k, v in row.items():
                if str(k).lower() == right_key.lower():
                    val = v
                    break
        index.setdefault(str(val), []).append(row)

    merged: List[Dict[str, Any]] = []
    for row in left:
        val = None
        if left_key in row:
            val = row[left_key]
        else:
            for k, v in row.items():
                if str(k).lower() == left_key.lower():
                    val = v
                    break
        matches = index.get(str(val), [None])
        for m in matches:
            if m is None:
                merged.append({**{f"left_{k}": v for k, v in row.items()}})
            else:
                combined = {**{f"a_{k}": v for k, v in row.items()}, **{f"b_{k}": v for k, v in m.items()}}
                merged.append(combined)
    return merged[:2000]


def _merge_keys(
    hop_results: Sequence[Dict[str, Any]],
    join_edge: Dict[str, Any],
) -> tuple[str, str]:
    """Prefer each hop's own key_field so a reversed hop order still merges.

    The fallback planner puts the parent (edge ``to``) first. An LLM plan
    can reverse that. The edge fields are only a fallback.
    """
    left = str(
        (hop_results[0] or {}).get("key_field")
        or join_edge.get("to_field")
        or ""
    )
    right = str(
        (hop_results[1] or {}).get("key_field")
        or join_edge.get("from_field")
        or ""
    )
    return left, right


async def group_hop_executer_node(state: NLSQLState) -> dict:
    hops = list(state.get("hop_plan") or [])
    if state.get("group_join_blocked"):
        return {
            "query_result": [],
            "rows_count": 0,
            "execution_error": None,
            "final_response": (state.get("group_join_blocked") or {}).get("message")
            or state.get("final_response"),
        }

    if not hops:
        return {
            "query_result": [],
            "rows_count": 0,
            "execution_error": "No hop plan to execute",
        }

    await adispatch_custom_event(
        "group_hop_exec_start",
        {"message": f"Executing {len(hops)} cross-source hop(s)…", "hop_count": len(hops)},
    )

    hop_results: List[Dict[str, Any]] = []
    keys: List[Any] = []
    join_edge = (state.get("assembled_context") or {}).get("group_join_edge") or {}

    for idx, hop in enumerate(hops[:2]):
        cid = hop.get("connection_id")
        engine = str(hop.get("engine") or "").lower()
        sql_or_query = str(hop.get("sql_or_query") or "")
        key_field = str(hop.get("key_field") or "") or None

        await adispatch_custom_event(
            "group_hop_exec_step",
            {
                "message": f"Querying connection {cid} ({engine or 'db'})…",
                "connection_id": cid,
                "hop_index": idx,
            },
        )

        conn_id_int, pool = _pool_for(cid)
        if not engine:
            engine = str(_pool_type(cid) or "").lower()
        rows: List[Dict[str, Any]] = []
        err = None
        try:
            if engine in {"mongodb", "mongo"}:
                rows = await _run_mongo(
                    pool,
                    sql_or_query,
                    key_field or "",
                    keys if idx > 0 else None,
                )
            else:
                if pool is None:
                    raise RuntimeError(f"No SQL pool for connection_id={cid}")
                sql = sql_or_query
                params: Dict[str, Any] = {}
                if idx > 0:
                    # Keys come from the previous hop's result set -- i.e. from
                    # a different connection. Bind them as parameters so their
                    # content can never alter this statement.
                    sql, params = _build_keys_params(sql, keys)
                rows = await _run_sql(pool, sql, params)
        except Exception as exc:
            _log.exception("[group_hop_exec] hop %s failed: %s", idx, exc)
            err = str(exc)

        hop_results.append(
            {
                "connection_id": conn_id_int,
                "engine": engine,
                "rows": rows,
                "error": err,
                "key_field": key_field,
                "sql_or_query": sql_or_query,
            }
        )
        if err:
            # Keep whatever earlier hops already returned. A later hop would
            # run with missing keys and look like an empty dataset, so stop
            # here and report the surviving side as a partial answer.
            break

        if idx == 0 and key_field:
            keys = _extract_keys(rows, key_field)
            if not keys:
                _log.warning("[group_hop_exec] hop0 produced no keys for field=%s", key_field)

    # Merge
    await adispatch_custom_event("group_hop_merge", {"message": "Merging cross-source results…"})
    if len(hop_results) == 1:
        merged = hop_results[0]["rows"]
    elif hop_results[-1].get("error"):
        merged = hop_results[0]["rows"]
    else:
        left_key, right_key = _merge_keys(hop_results, join_edge)
        merged = _merge_frames(
            hop_results[0]["rows"],
            hop_results[1]["rows"],
            left_key=left_key,
            right_key=right_key,
        )

    primary_cid = hop_results[0].get("connection_id")

    # A member that failed contributed nothing, but the answer must not read
    # as complete. The merged rows are only one side of the answer, so the
    # partial state is reported explicitly and the synthesiser surfaces it.
    failed_hops = [
        {
            "connection_id": hop.get("connection_id"),
            "error": hop.get("error"),
        }
        for hop in hop_results
        if hop.get("error")
    ]
    partial = bool(failed_hops)

    return {
        "hop_results": hop_results,
        "merged_result": merged,
        "query_result": merged,
        "rows_count": len(merged),
        # Surviving rows are a real answer. Only a total failure is an error.
        "execution_error": (
            (failed_hops[0].get("error") if failed_hops else None)
            if (partial and not merged)
            else None
        ),
        "connection_id": str(primary_cid) if primary_cid is not None else state.get("connection_id"),
        "sql_retry_count": 0,
        "partial_result": partial,
        "partial_sources": failed_hops,
    }
