"""On-demand LangSmith trace → debug sidepanel accordion.

Stream path only stamps langsmith_run_id. All LS HTTP + enrichment lives here,
triggered when the frontend hits the debug-trace endpoints.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models import ChatMessage, ChatSession, KBKnowledgeEntity, User
from services.runtime_settings import get_langsmith_runtime_config
from utils.report_helpers import convert_decimals_for_json

_log = logging.getLogger("nlsql.debug_trace")

# Full display titles — never shorten.
ACCORDION_TITLES: dict[str, str] = {
    "phase1_breakdown": "Phase 1 Breakdown",
    "mini_explainer": "Mini Explainer",
    "feedback": "Feedback",
    "grounding": "Grounding",
    "planner": "Planner",
    "phase3_assembler": "Phase 3 Assembler",
    "phase4_context_validator": "Phase 4 Context Validator",
    "phase5_sql_gen": "Phase 5 SQL Gen",
    "validator": "Validator",
    "executer": "Executer",
    "reflector": "Reflector",
    "synthesiser": "Synthesiser",
    "explainer": "Explainer",
}

# Prefer this order when start_time ties / missing.
_ACCORDION_ORDER = {name: idx for idx, name in enumerate(ACCORDION_TITLES)}


def _json_safe(value: Any) -> Any:
    try:
        return convert_decimals_for_json(value)
    except Exception:
        try:
            return json.loads(json.dumps(value, default=str))
        except Exception:
            return str(value)


def _latency_ms(start: Any, end: Any) -> Optional[int]:
    if not isinstance(start, datetime) or not isinstance(end, datetime):
        return None
    return max(0, int((end - start).total_seconds() * 1000))


def _flatten_runs(run: Any) -> list[Any]:
    """DFS flatten of LangSmith Run.child_runs."""
    out: list[Any] = []
    stack = [run]
    seen: set[str] = set()
    while stack:
        current = stack.pop()
        if current is None:
            continue
        rid = str(getattr(current, "id", "") or "")
        if rid and rid in seen:
            continue
        if rid:
            seen.add(rid)
        out.append(current)
        children = list(getattr(current, "child_runs", None) or [])
        # Preserve chronological order by appending reversed then popping.
        for child in reversed(children):
            stack.append(child)
    return out


def _pick_accordion_runs(flat_runs: list[Any]) -> list[Any]:
    """One run per accordion node name (first occurrence by start_time)."""
    by_name: dict[str, Any] = {}
    for run in flat_runs:
        name = str(getattr(run, "name", "") or "")
        if name not in ACCORDION_TITLES:
            continue
        existing = by_name.get(name)
        if existing is None:
            by_name[name] = run
            continue
        cur_start = getattr(run, "start_time", None)
        prev_start = getattr(existing, "start_time", None)
        if isinstance(cur_start, datetime) and isinstance(prev_start, datetime):
            if cur_start < prev_start:
                by_name[name] = run
        elif cur_start and not prev_start:
            by_name[name] = run

    ordered = sorted(
        by_name.items(),
        key=lambda item: (
            (
                item[1].start_time.timestamp()
                if isinstance(getattr(item[1], "start_time", None), datetime)
                else float("inf")
            ),
            _ACCORDION_ORDER.get(item[0], 999),
        ),
    )
    return [run for _, run in ordered]


def _entity_description(row: KBKnowledgeEntity) -> str:
    for field in (
        row.approved_description,
        row.ai_description,
        row.source_description,
        row.business_name,
    ):
        text = (field or "").strip()
        if text:
            return text
    return ""


def _collect_grounding_names(outputs: Any) -> tuple[list[str], list[tuple[str, str]]]:
    """Extract table names + (table, column) pairs from grounding outputs."""
    tables: list[str] = []
    columns: list[tuple[str, str]] = []
    if not isinstance(outputs, dict):
        return tables, columns

    for key in ("grounded_tables", "available_tables"):
        raw = outputs.get(key) or []
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, str) and item.strip():
                    tables.append(item.strip())
                elif isinstance(item, dict):
                    name = (
                        item.get("table")
                        or item.get("table_name")
                        or item.get("name")
                        or ""
                    )
                    if str(name).strip():
                        tables.append(str(name).strip())

    column_context = outputs.get("column_context") or {}
    if isinstance(column_context, dict):
        for table_name, cols in column_context.items():
            t = str(table_name or "").strip()
            if t:
                tables.append(t)
            if isinstance(cols, dict):
                for col_name in cols.keys():
                    c = str(col_name or "").strip()
                    if t and c:
                        columns.append((t, c))
            elif isinstance(cols, list):
                for col in cols:
                    if isinstance(col, str) and col.strip() and t:
                        columns.append((t, col.strip()))
                    elif isinstance(col, dict):
                        c = str(col.get("column") or col.get("name") or "").strip()
                        if t and c:
                            columns.append((t, c))

    # Dedup preserve order
    seen_t: set[str] = set()
    uniq_tables: list[str] = []
    for t in tables:
        key = t.lower()
        if key in seen_t:
            continue
        seen_t.add(key)
        uniq_tables.append(t)

    seen_c: set[tuple[str, str]] = set()
    uniq_cols: list[tuple[str, str]] = []
    for t, c in columns:
        key = (t.lower(), c.lower())
        if key in seen_c:
            continue
        seen_c.add(key)
        uniq_cols.append((t, c))

    return uniq_tables, uniq_cols


async def enrich_grounding_from_db(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    outputs: Any,
) -> dict[str, Any]:
    """Lookup stored KB descriptions for tables/columns referenced in grounding.

    If LangSmith outputs only name tables (no column_context), still load every
    current column entity for those tables so the UI can nest cols under tables.
    """
    table_names, column_pairs = _collect_grounding_names(outputs)
    if not company_code or not connection_id or (not table_names and not column_pairs):
        return {"tables": [], "columns": []}

    all_tables = list({*table_names, *[t for t, _ in column_pairs]})
    result = await db.execute(
        select(KBKnowledgeEntity).where(
            and_(
                KBKnowledgeEntity.company_code == company_code,
                KBKnowledgeEntity.connection_id == connection_id,
                KBKnowledgeEntity.is_current == 1,
                KBKnowledgeEntity.table_name.in_(all_tables),
            )
        )
    )
    rows = list(result.scalars().all())

    table_desc: dict[str, str] = {}
    # Preserve canonical casing from first sighting.
    table_canon: dict[str, str] = {t.lower(): t for t in all_tables}
    col_desc: dict[tuple[str, str], dict[str, str]] = {}
    for row in rows:
        tname = (row.table_name or "").strip()
        if not tname:
            continue
        tkey = tname.lower()
        table_canon.setdefault(tkey, tname)
        desc = _entity_description(row)
        if (row.entity_type or "").lower() == "table" or not row.column_name:
            if desc and tkey not in table_desc:
                table_desc[tkey] = desc
            continue
        cname = (row.column_name or "").strip()
        if not cname:
            continue
        ckey = (tkey, cname.lower())
        if ckey not in col_desc:
            col_desc[ckey] = {
                "table": table_canon[tkey],
                "name": cname,
                "description": desc,
            }
        elif desc and not col_desc[ckey]["description"]:
            col_desc[ckey]["description"] = desc

    # Prefer LS-named columns first; fill remaining KB columns for each table.
    columns_out: list[dict[str, str]] = []
    seen_cols: set[tuple[str, str]] = set()
    for t, c in column_pairs:
        key = (t.lower(), c.lower())
        seen_cols.add(key)
        hit = col_desc.get(key)
        columns_out.append({
            "table": hit["table"] if hit else t,
            "name": hit["name"] if hit else c,
            "description": hit["description"] if hit else "",
        })
    for key, hit in sorted(col_desc.items(), key=lambda item: (item[0][0], item[0][1])):
        if key in seen_cols:
            continue
        columns_out.append(hit)

    tables_out = [
        {
            "name": name,
            "description": table_desc.get(name.lower(), ""),
        }
        for name in table_names
    ]
    # Ensure every table that only appeared via columns still listed.
    for tkey, canon in table_canon.items():
        if any(t["name"].lower() == tkey for t in tables_out):
            continue
        tables_out.append({
            "name": canon,
            "description": table_desc.get(tkey, ""),
        })

    return {"tables": tables_out, "columns": columns_out}


def fetch_langsmith_run_tree(run_id: str) -> Any:
    """Blocking LangSmith read — call via asyncio.to_thread from async handlers."""
    cfg = get_langsmith_runtime_config()
    api_key = (cfg.get("api_key") or "").strip()
    if not api_key:
        raise RuntimeError("LANGSMITH_API_KEY not configured")

    from langsmith import Client

    endpoint = (cfg.get("endpoint") or "https://api.smith.langchain.com").strip()
    client = Client(api_key=api_key, api_url=endpoint)
    return client.read_run(run_id, load_child_runs=True)


async def build_debug_trace(
    run_id: str,
    db: AsyncSession,
    *,
    company_code: str = "",
    connection_id: int = 0,
) -> dict[str, Any]:
    """Fetch LS tree + map accordion steps; enrich grounding from DB."""
    import asyncio

    try:
        root = await asyncio.to_thread(fetch_langsmith_run_tree, run_id)
    except Exception as exc:
        _log.warning("[debug_trace] LangSmith read failed run_id=%s: %s", run_id, exc)
        raise

    flat = _flatten_runs(root)
    accordion_runs = _pick_accordion_runs(flat)

    steps: list[dict[str, Any]] = []
    for run in accordion_runs:
        name = str(getattr(run, "name", "") or "")
        outputs = getattr(run, "outputs", None)
        inputs = getattr(run, "inputs", None)
        step: dict[str, Any] = {
            "name": name,
            "title": ACCORDION_TITLES.get(name, name),
            "run_id": str(getattr(run, "id", "") or ""),
            "status": getattr(run, "status", None) or ("error" if getattr(run, "error", None) else "success"),
            "error": getattr(run, "error", None),
            "latency_ms": _latency_ms(
                getattr(run, "start_time", None),
                getattr(run, "end_time", None),
            ),
            "start_time": (
                getattr(run, "start_time", None).isoformat()
                if isinstance(getattr(run, "start_time", None), datetime)
                else None
            ),
            "end_time": (
                getattr(run, "end_time", None).isoformat()
                if isinstance(getattr(run, "end_time", None), datetime)
                else None
            ),
            "input": _json_safe(inputs),
            "output": _json_safe(outputs),
            "enrichment": None,
        }
        if name == "grounding":
            step["enrichment"] = await enrich_grounding_from_db(
                db,
                company_code=company_code,
                connection_id=connection_id,
                outputs=outputs if isinstance(outputs, dict) else {},
            )
        steps.append(step)

    return {
        "langsmith_run_id": str(getattr(root, "id", "") or run_id),
        "trace_id": str(getattr(root, "trace_id", "") or ""),
        "name": getattr(root, "name", None),
        "status": getattr(root, "status", None),
        "latency_ms": _latency_ms(
            getattr(root, "start_time", None),
            getattr(root, "end_time", None),
        ),
        "steps": steps,
    }


async def resolve_run_id_from_message(
    db: AsyncSession,
    message_id: int,
    current_user: User,
) -> tuple[str, int, str, int]:
    """Return (langsmith_run_id, session_id, company_code, connection_id)."""
    result = await db.execute(
        select(ChatMessage, ChatSession)
        .join(ChatSession, ChatSession.id == ChatMessage.session_id)
        .where(ChatMessage.id == message_id)
    )
    row = result.first()
    if not row:
        raise LookupError("message not found")

    message, session = row
    if int(session.user_id) != int(current_user.id) and not current_user.is_admin():
        raise PermissionError("not allowed to debug this message")

    tp_raw = message.thought_process or ""
    try:
        tp = json.loads(tp_raw) if tp_raw else {}
    except Exception:
        tp = {}
    if not isinstance(tp, dict):
        tp = {}

    run_id = str(tp.get("langsmith_run_id") or "").strip()
    if not run_id:
        raise LookupError("langsmith_run_id not stored on this message")

    company_code = str(getattr(current_user, "company_id", "") or "")
    connection_id = int(message.connection_id or session.connection_id or 0)
    return run_id, int(session.id), company_code, connection_id
