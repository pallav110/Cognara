"""
DDL Update Sub-paths Node

The single LangGraph node that handles all schema-level work for ddl_update mode.
Internally runs up to three sub-paths concurrently via asyncio.gather():

  Sub-path A — new tables  : agent1_scoped → agent2_scoped → agent3_scoped
  Sub-path B — new columns : col_schema_fetch → agent2_col_scoped → agent3_col_scoped
  Sub-path C — always      : compute deletion targets for tables/columns

LangGraph sees only one node. The parallelism is internal.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Set

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Sub-path C helper — pure computation, no I/O
# ---------------------------------------------------------------------------

def _compute_deletion_targets(state: Dict[str, Any]):
    """Translate diff lists into flat delete target lists."""
    by_table = list(state.get("deleted_table_names", []))
    by_col: List[str] = []
    for table, cols in (state.get("deleted_columns") or {}).items():
        for col in cols:
            by_col.append(f"{table}.{col}")
    return by_table, by_col


# ---------------------------------------------------------------------------
# Qdrant fetch for sub-path B
# ---------------------------------------------------------------------------

async def _col_schema_fetch(
    company_code: str,
    connection_id: Any,
    new_columns: Dict[str, List[str]],
):
    """Fetch existing column + join records (for dedup/seen_pairs) and all table records
    (for Agent 3 full schema context) from Qdrant.

    Returns:
        existing_column_point_ids : {"table.col" → hex_point_id}
        existing_join_pair_ids    : set of canonical pair_ids
        existing_table_payloads   : list of raw Qdrant table payloads (all tables for company)
    """
    if not new_columns:
        return {}, set(), []

    from qdrant_client.models import Filter, FieldCondition, MatchAny, MatchValue
    from knowledge_base.storage.qdrant_kb_store import get_kb_collection_name, get_qdrant_client_async

    affected   = list(new_columns.keys())
    kb_log     = logging.getLogger(f"kb_run.{company_code}")
    client     = await get_qdrant_client_async()
    collection = get_kb_collection_name(company_code, connection_id)
    conn = str(connection_id)

    # ── Scroll 1: column + join records for affected tables (dedup + seen_pairs seed) ──
    existing_column_point_ids: Dict[str, str] = {}
    existing_join_pair_ids: Set[str] = set()
    offset    = None
    batch_num = 0

    kb_log.info(
        "[SUB-PATH B] _col_schema_fetch START — fetching column+join records for tables %s",
        affected,
    )

    while True:
        batch, offset = await client.scroll(
            collection_name=collection,
            scroll_filter=Filter(must=[
                FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                FieldCondition(key="connection_id", match=MatchValue(value=conn)),
                FieldCondition(key="type",   match=MatchAny(any=["column", "join"])),
                FieldCondition(key="tables", match=MatchAny(any=affected)),
            ]),
            limit=2000,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        batch_num += 1
        cols_in_batch  = 0
        joins_in_batch = 0
        for pt in batch:
            p  = pt.payload or {}
            sd = p.get("structureddata", {})
            if p.get("type") == "column":
                col_id = f"{sd.get('table', sd.get('tablename', ''))}.{sd.get('column', '')}"
                existing_column_point_ids[col_id] = str(pt.id)
                cols_in_batch += 1
            elif p.get("type") == "join":
                pair_id = sd.get("column_pair_id", "")
                if pair_id:
                    existing_join_pair_ids.add(pair_id)
                joins_in_batch += 1
        kb_log.info(
            "[SUB-PATH B] _col_schema_fetch col+join batch %d — columns: %d, joins: %d",
            batch_num, cols_in_batch, joins_in_batch,
        )
        if offset is None:
            break

    kb_log.info(
        "[SUB-PATH B] _col_schema_fetch col+join DONE — total columns fetched: %d, total joins fetched: %d",
        len(existing_column_point_ids), len(existing_join_pair_ids),
    )

    # ── Scroll 2: all table records for the company (Agent 3 full schema context) ──
    existing_table_payloads: List[Dict[str, Any]] = []
    offset    = None
    batch_num = 0

    kb_log.info(
        "[SUB-PATH B] _col_schema_fetch — fetching all table records for company=%s…",
        company_code,
    )

    while True:
        batch, offset = await client.scroll(
            collection_name=collection,
            scroll_filter=Filter(must=[
                FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                FieldCondition(key="connection_id", match=MatchValue(value=conn)),
                FieldCondition(key="type", match=MatchAny(any=["table"])),
            ]),
            limit=2000,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        batch_num += 1
        for pt in batch:
            p = pt.payload or {}
            if p.get("type") == "table":
                existing_table_payloads.append(p)
        kb_log.info(
            "[SUB-PATH B] _col_schema_fetch table batch %d — tables in batch: %d",
            batch_num, len(batch),
        )
        if offset is None:
            break

    kb_log.info(
        "[SUB-PATH B] _col_schema_fetch table DONE — total tables fetched: %d",
        len(existing_table_payloads),
    )

    logger.info(
        "_col_schema_fetch: columns=%d  join_pairs=%d  tables=%d  for company=%s",
        len(existing_column_point_ids), len(existing_join_pair_ids),
        len(existing_table_payloads), company_code,
    )
    return existing_column_point_ids, existing_join_pair_ids, existing_table_payloads


# ---------------------------------------------------------------------------
# Shared helper — normalize a Qdrant table payload to agent3-expected format
# ---------------------------------------------------------------------------

def _qdrant_to_table_dict(p: Dict[str, Any]) -> Dict[str, Any]:
    """Convert a raw Qdrant table payload to the dict shape agent3b/3c/3d expect.

    Qdrant stores: { structureddata: { tablename: "...", columns: ["col1", ...] } }
    agent3 expects: { table_name: "...", columns: [{"name": "col1"}, ...] }
    """
    sd        = p.get("structureddata", {})
    tname     = sd.get("tablename", "") or (p.get("tables", [""])[0] if p.get("tables") else "")
    col_names = sd.get("columns", []) or p.get("columns", [])
    return {
        "table_name": tname,
        "columns": [{"name": c} for c in col_names] if col_names else [],
    }


# ---------------------------------------------------------------------------
# Sub-path A — new tables
# ---------------------------------------------------------------------------

async def _run_new_tables_subpath(state: Dict[str, Any]) -> Dict[str, Any]:
    """Run scoped agent 1/2/3 for newly added tables only.

    Agent 3 receives ALL tables (new + existing from Qdrant) so it can detect
    FK relationships between new tables and existing ones.
    """
    import logging as _logging
    from knowledge_base.agents.agent1_tables import (
        parse_tables_from_ddl, agent1b_table_classifier, agent1c_table_enricher,
    )
    from knowledge_base.agents.agent2_columns import run_agent2a, run_agent2b, run_agent2c
    from knowledge_base.agents.agent3_relationships import (
        run_agent3a, run_agent3b, run_agent3c, run_agent3d, run_agent3e,
        _make_pair_id,
    )
    from qdrant_client.models import Filter, FieldCondition, MatchValue, MatchAny
    from knowledge_base.storage.qdrant_kb_store import get_kb_collection_name, get_qdrant_client_async

    new_table_names = set(state.get("new_table_names", []))
    company_code    = state.get("company_code", "")
    connection_id   = state.get("connection_id")
    ddl             = state.get("ddl", "")
    doc_context     = state.get("doc_context")

    kb_log = _logging.getLogger(f"kb_run.{company_code}")
    kb_log.info("[SUB-PATH A] START — new_table_names=%s  ddl_len=%d", sorted(new_table_names), len(ddl))

    # Parse full DDL, filter to new tables only
    all_parsed = parse_tables_from_ddl(ddl)
    parsed_names = [t["table_name"] for t in all_parsed]
    kb_log.info(
        "[SUB-PATH A] parse_tables_from_ddl → %d tables: %s",
        len(all_parsed), parsed_names,
    )

    new_tables = [t for t in all_parsed if t["table_name"] in new_table_names]
    kb_log.info(
        "[SUB-PATH A] After filtering to new_table_names: %d tables: %s",
        len(new_tables), [t["table_name"] for t in new_tables],
    )

    if not new_tables:
        kb_log.info("[SUB-PATH A] EARLY RETURN — no new tables matched after DDL parse+filter")
        logger.info("_run_new_tables_subpath: no new tables after filtering")
        return {"table_annotations": [], "column_annotations": [], "relationship_annotations": []}

    # ── Agent 1B/1C — classify and enrich new tables ──────────────────────
    kb_log.info("[SUB-PATH A] Running agent1b_table_classifier on %d tables…", len(new_tables))
    temp_state = {"tables": new_tables, "doc_context": doc_context, "company_code": company_code}
    temp_state = agent1b_table_classifier(temp_state)
    kb_log.info("[SUB-PATH A] agent1b done. Running agent1c_table_enricher…")
    try:
        temp_state = await agent1c_table_enricher(temp_state)
    except Exception as _e1c:
        kb_log.error("[SUB-PATH A] agent1c_table_enricher RAISED: %s", _e1c, exc_info=True)
        raise
    table_annotations = temp_state.get("table_annotations", [])
    kb_log.info("[SUB-PATH A] agent1c done → %d table_annotations", len(table_annotations))

    # ── Agent 2A/2B/2C — profile columns of new tables ────────────────────
    kb_log.info("[SUB-PATH A] Running agent2a (column extraction)…")
    columns_raw = run_agent2a(new_tables, company_code)
    kb_log.info("[SUB-PATH A] agent2a → %d raw columns. Running agent2b…", len(columns_raw))
    columns_cls = run_agent2b(columns_raw, new_tables, company_code)
    kb_log.info("[SUB-PATH A] agent2b → %d classified columns. Running agent2c…", len(columns_cls))
    try:
        column_annotations = await run_agent2c(columns_cls, company_code)
    except Exception as _e2c:
        kb_log.error("[SUB-PATH A] run_agent2c RAISED: %s", _e2c, exc_info=True)
        raise
    kb_log.info("[SUB-PATH A] agent2c done → %d column_annotations", len(column_annotations))

    # ── Fetch existing Qdrant table + join records for agent 3 context ────
    kb_log.info("[SUB-PATH A] Fetching existing table+join records from Qdrant for company=%s…", company_code)
    client     = await get_qdrant_client_async()
    collection = get_kb_collection_name(company_code, connection_id)
    conn = str(connection_id)
    qdrant_tables: List[Dict[str, Any]] = []
    existing_join_pairs: Set[str] = set()
    offset = None

    while True:
        batch, offset = await client.scroll(
            collection_name=collection,
            scroll_filter=Filter(must=[
                FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                FieldCondition(key="connection_id", match=MatchValue(value=conn)),
                FieldCondition(key="type", match=MatchAny(any=["table", "join"])),
            ]),
            limit=5000,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        for pt in batch:
            p  = pt.payload or {}
            sd = p.get("structureddata", {})
            if p.get("type") == "table":
                qdrant_tables.append(p)
            elif p.get("type") == "join":
                # KB records store left/right fields in structureddata, not column_pair_id
                lt = sd.get("left_table", "")
                lc = sd.get("left_column", "")
                rt = sd.get("right_table", "")
                rc = sd.get("right_column", "")
                if lt and rt:
                    existing_join_pairs.add(_make_pair_id(lt, lc, rt, rc))
        if offset is None:
            break

    kb_log.info(
        "[SUB-PATH A] Qdrant fetch done → %d existing tables, %d existing join pairs",
        len(qdrant_tables), len(existing_join_pairs),
    )

    normalized_qdrant_tables = [_qdrant_to_table_dict(p) for p in qdrant_tables]
    kb_log.info(
        "[SUB-PATH A] Normalized %d Qdrant tables: %s",
        len(normalized_qdrant_tables),
        [t["table_name"] for t in normalized_qdrant_tables],
    )

    # All tables = new tables (from DDL) + existing tables (normalized from Qdrant)
    all_tables  = new_tables + normalized_qdrant_tables
    all_columns = columns_cls

    # ── Agent 3A/3B/3C/3D/3E scoped to new tables ─────────────────────────
    kb_log.info(
        "[SUB-PATH A] Running agent3a on %d new tables + agent3b/3c on %d total tables…",
        len(new_tables), len(all_tables),
    )
    a3_state = run_agent3a(new_tables, doc_context)
    doc_relationships = a3_state.get("relationships", [])
    kb_log.info("[SUB-PATH A] agent3a → %d doc relationships", len(doc_relationships))

    candidates_b = run_agent3b(
        all_tables, all_columns, existing_join_pairs, company_code,
        relationships=doc_relationships,
    )
    kb_log.info("[SUB-PATH A] agent3b → %d candidates", len(candidates_b))

    try:
        candidates_c = await run_agent3c(all_tables, all_columns, doc_relationships, existing_join_pairs, company_code)
    except Exception as _e3c:
        kb_log.error("[SUB-PATH A] run_agent3c RAISED: %s", _e3c, exc_info=True)
        raise
    kb_log.info("[SUB-PATH A] agent3c → %d candidates (total candidates=%d)", len(candidates_c), len(candidates_b) + len(candidates_c))

    try:
        relationship_annotations = await run_agent3d(
            relationships=doc_relationships,
            relationship_candidates=candidates_b + candidates_c,
            tables=all_tables,
            columns=all_columns,
            company_code=company_code,
        )
    except Exception as _e3d:
        kb_log.error("[SUB-PATH A] run_agent3d RAISED: %s", _e3d, exc_info=True)
        raise
    kb_log.info("[SUB-PATH A] agent3d → %d relationship_annotations (pre-filter)", len(relationship_annotations))

    # Filter: only keep joins where at least one endpoint is a new table
    relationship_annotations = [
        r for r in relationship_annotations
        if (r.get("structureddata", r).get("left_table", "") in new_table_names
            or r.get("structureddata", r).get("right_table", "") in new_table_names)
    ]
    kb_log.info("[SUB-PATH A] After new-table filter → %d relationship_annotations", len(relationship_annotations))

    kb_log.info(
        "[SUB-PATH A] COMPLETE — table_annotations=%d  column_annotations=%d  relationship_annotations=%d",
        len(table_annotations), len(column_annotations), len(relationship_annotations),
    )
    logger.info(
        "_run_new_tables_subpath: %d table_annotations, %d column_annotations, %d relationship_annotations",
        len(table_annotations), len(column_annotations), len(relationship_annotations),
    )
    return {
        "table_annotations":        table_annotations,
        "column_annotations":       column_annotations,
        "relationship_annotations": relationship_annotations,
    }


# ---------------------------------------------------------------------------
# Sub-path B — new columns in existing tables
# ---------------------------------------------------------------------------

async def _run_new_columns_subpath(state: Dict[str, Any]) -> Dict[str, Any]:
    """Run scoped agent 2/3 for newly added columns in existing tables.

    Agent 3 receives ALL tables (scoped new-column tables + all existing from Qdrant)
    so it can detect FK relationships between new columns and other tables in the schema.
    """
    import logging as _logging
    from knowledge_base.agents.agent1_tables import parse_tables_from_ddl
    from knowledge_base.agents.agent2_columns import run_agent2a, run_agent2b, run_agent2c
    from knowledge_base.agents.agent3_relationships import run_agent3b, run_agent3c, run_agent3d

    new_columns  = state.get("new_columns", {})
    company_code = state.get("company_code", "")
    ddl          = state.get("ddl", "")

    kb_log = _logging.getLogger(f"kb_run.{company_code}")
    kb_log.info(
        "[SUB-PATH B] START — new_columns=%s  ddl_len=%d",
        {t: len(cols) for t, cols in new_columns.items()}, len(ddl),
    )

    # Fetch existing column/join records (dedup + seen_pairs) and all table records (Agent 3 context)
    existing_col_ids, existing_join_pairs, existing_table_payloads = await _col_schema_fetch(
        company_code, state.get("connection_id"), new_columns,
    )

    # Parse full DDL, filter to affected tables and new columns only
    all_parsed = parse_tables_from_ddl(ddl)
    kb_log.info("[SUB-PATH B] parse_tables_from_ddl → %d tables total", len(all_parsed))

    scoped_tables: List[Dict[str, Any]] = []
    for table in all_parsed:
        tname = table["table_name"]
        if tname not in new_columns:
            continue
        new_col_names = set(new_columns[tname])
        filtered_cols = [c for c in table.get("columns", []) if c["name"] in new_col_names]
        if filtered_cols:
            scoped_tables.append({**table, "columns": filtered_cols})

    kb_log.info(
        "[SUB-PATH B] After DDL scope filter — %d affected tables: %s",
        len(scoped_tables), [t["table_name"] for t in scoped_tables],
    )

    if not scoped_tables:
        kb_log.info("[SUB-PATH B] EARLY RETURN — no new columns matched after DDL parse+filter")
        logger.info("_run_new_columns_subpath: no new columns after filtering")
        return {
            "existing_column_point_ids": existing_col_ids,
            "existing_join_pair_ids":    existing_join_pairs,
            "column_annotations":        [],
            "relationship_annotations":  [],
        }

    # ── Agent 2 scoped to new columns ────────────────────────────────────
    kb_log.info("[SUB-PATH B] Running agent2a on %d scoped tables…", len(scoped_tables))
    columns_raw = run_agent2a(scoped_tables, company_code)
    kb_log.info("[SUB-PATH B] agent2a → %d raw columns", len(columns_raw))

    # Columns present in both deleted_columns and new_columns are type-changed columns.
    # They already exist in Qdrant with the old type, so the normal dedup would skip them —
    # but we must pass them through so a fresh annotation is generated and
    # connection_table_preference gets re-populated with the updated type.
    from knowledge_base.models.schema_contract import make_column_id as _make_col_id
    type_changed_col_ids = {
        _make_col_id(tbl, col)
        for tbl, cols in state.get("deleted_columns", {}).items()
        for col in cols
        if col in state.get("new_columns", {}).get(tbl, [])
    }

    before_dedup = len(columns_raw)
    columns_raw = [
        c for c in columns_raw
        if c.get("column_id", "") not in existing_col_ids
        or c.get("column_id", "") in type_changed_col_ids
    ]
    kb_log.info(
        "[SUB-PATH B] Dedup — skipped %d already-in-Qdrant columns, %d remaining (%d type-change bypassed). Running agent2b…",
        before_dedup - len(columns_raw), len(columns_raw), len(type_changed_col_ids),
    )

    columns_cls = run_agent2b(columns_raw, scoped_tables, company_code)
    kb_log.info("[SUB-PATH B] agent2b → %d classified columns. Running agent2c…", len(columns_cls))

    try:
        column_annotations = await run_agent2c(columns_cls, company_code)
    except Exception as _e2c:
        kb_log.error("[SUB-PATH B] run_agent2c RAISED: %s", _e2c, exc_info=True)
        raise
    kb_log.info("[SUB-PATH B] agent2c done → %d column_annotations", len(column_annotations))

    # ── Build full table list for Agent 3 ────────────────────────────────
    # scoped_tables already have the correct new-column shape; exclude their names from
    # Qdrant tables to avoid duplicates, then merge.
    scoped_table_names = {t["table_name"] for t in scoped_tables}
    normalized_qdrant_tables = [
        _qdrant_to_table_dict(p) for p in existing_table_payloads
    ]
    normalized_qdrant_tables = [t for t in normalized_qdrant_tables if t["table_name"] not in scoped_table_names]
    all_tables = scoped_tables + normalized_qdrant_tables

    kb_log.info(
        "[SUB-PATH B] Agent 3 context — scoped tables: %d, existing Qdrant tables: %d, total: %d",
        len(scoped_tables), len(normalized_qdrant_tables), len(all_tables),
    )

    # ── Agent 3: joins involving new columns ─────────────────────────────
    kb_log.info(
        "[SUB-PATH B] Running agent3b on %d total tables (%d scoped + %d existing)…",
        len(all_tables), len(scoped_tables), len(normalized_qdrant_tables),
    )
    candidates_b = run_agent3b(all_tables, columns_cls, existing_join_pairs, company_code)
    kb_log.info("[SUB-PATH B] agent3b → %d candidates", len(candidates_b))

    try:
        candidates_c = await run_agent3c(all_tables, columns_cls, [], existing_join_pairs, company_code)
    except Exception as _e3c:
        kb_log.error("[SUB-PATH B] run_agent3c RAISED: %s", _e3c, exc_info=True)
        raise
    kb_log.info(
        "[SUB-PATH B] agent3c → %d candidates (total candidates=%d)",
        len(candidates_c), len(candidates_b) + len(candidates_c),
    )

    try:
        relationship_annotations = await run_agent3d(
            relationships=[],
            relationship_candidates=candidates_b + candidates_c,
            tables=all_tables,
            columns=columns_cls,
            company_code=company_code,
        )
    except Exception as _e3d:
        kb_log.error("[SUB-PATH B] run_agent3d RAISED: %s", _e3d, exc_info=True)
        raise
    kb_log.info("[SUB-PATH B] agent3d → %d relationship_annotations (pre-filter)", len(relationship_annotations))

    # Filter: only joins where at least one endpoint column is in new_columns
    new_col_set = {
        f"{tbl}.{col}"
        for tbl, cols in new_columns.items()
        for col in cols
    }
    relationship_annotations = [
        r for r in relationship_annotations
        if (
            f"{r.get('structureddata', r).get('left_table', '')}.{r.get('structureddata', r).get('left_column', '')}" in new_col_set
            or f"{r.get('structureddata', r).get('right_table', '')}.{r.get('structureddata', r).get('right_column', '')}" in new_col_set
        )
    ]
    kb_log.info("[SUB-PATH B] After new-column filter → %d relationship_annotations", len(relationship_annotations))

    kb_log.info(
        "[SUB-PATH B] COMPLETE — column_annotations=%d  relationship_annotations=%d",
        len(column_annotations), len(relationship_annotations),
    )
    logger.info(
        "_run_new_columns_subpath: %d column_annotations, %d relationship_annotations",
        len(column_annotations), len(relationship_annotations),
    )
    return {
        "existing_column_point_ids": existing_col_ids,
        "existing_join_pair_ids":    existing_join_pairs,
        "column_annotations":        column_annotations,
        "relationship_annotations":  relationship_annotations,
    }


# ---------------------------------------------------------------------------
# LangGraph node
# ---------------------------------------------------------------------------

async def ddl_sub_paths_node(state: Dict[str, Any]) -> Dict[str, Any]:
    """Run sub-paths A, B, C concurrently; merge and return updated state."""
    import logging as _logging
    import traceback as _tb

    company_code = state.get("company_code", "")
    kb_log = _logging.getLogger(f"kb_run.{company_code}")

    tasks  = []
    labels = []

    kb_log.info(
        "[DDL_SUB_PATHS] ENTER — new_table_names=%s  new_columns=%s  deleted_tables=%s",
        state.get("new_table_names", []),
        list((state.get("new_columns") or {}).keys()),
        state.get("deleted_table_names", []),
    )

    if state.get("new_table_names"):
        kb_log.info("[DDL_SUB_PATHS] Queuing sub-path A (new tables: %s)", state["new_table_names"])
        tasks.append(_run_new_tables_subpath(state))
        labels.append("A")
    else:
        kb_log.info("[DDL_SUB_PATHS] sub-path A SKIPPED — new_table_names is empty/falsy")

    if state.get("new_columns"):
        kb_log.info("[DDL_SUB_PATHS] Queuing sub-path B (new columns in: %s)", list(state["new_columns"].keys()))
        tasks.append(_run_new_columns_subpath(state))
        labels.append("B")
    else:
        kb_log.info("[DDL_SUB_PATHS] sub-path B SKIPPED — new_columns is empty/falsy")

    kb_log.info("[DDL_SUB_PATHS] Launching %d sub-path(s) via asyncio.gather…", len(tasks))
    results = await asyncio.gather(*tasks, return_exceptions=True)

    merged_table_ann: List = []
    merged_col_ann:   List = []
    merged_rel_ann:   List = []
    merged_extras:    Dict = {}

    for label, result in zip(labels, results):
        if isinstance(result, Exception):
            tb_str = "".join(_tb.format_exception(type(result), result, result.__traceback__))
            kb_log.error(
                "[DDL_SUB_PATHS] sub-path %s FAILED:\n%s",
                label, tb_str,
            )
            logger.error("ddl_sub_paths_node sub-path %s failed: %s", label, result)
            continue
        kb_log.info(
            "[DDL_SUB_PATHS] sub-path %s returned: table_ann=%d  col_ann=%d  rel_ann=%d",
            label,
            len(result.get("table_annotations", [])),
            len(result.get("column_annotations", [])),
            len(result.get("relationship_annotations", [])),
        )
        merged_table_ann.extend(result.get("table_annotations", []))
        merged_col_ann.extend(result.get("column_annotations", []))
        merged_rel_ann.extend(result.get("relationship_annotations", []))
        merged_extras.update({
            k: v for k, v in result.items()
            if k not in ("table_annotations", "column_annotations", "relationship_annotations")
        })

    # Dedup within merged lists by inputhash
    def _dedup(records: List) -> List:
        seen: Set[str] = set()
        out = []
        for r in records:
            h = r.get("inputhash", "")
            if h and h in seen:
                continue
            if h:
                seen.add(h)
            out.append(r)
        return out

    state["table_annotations"]        = _dedup(merged_table_ann)
    state["column_annotations"]       = _dedup(merged_col_ann)
    state["relationship_annotations"] = _dedup(merged_rel_ann)
    state.update(merged_extras)

    # Sub-path C — deletion targets (pure computation, always runs)
    kb_log.info(
        "[SUB-PATH C] ENTER — computing deletion targets from deleted_table_names=%s  deleted_columns=%s",
        state.get("deleted_table_names", []),
        list((state.get("deleted_columns") or {}).keys()),
    )
    by_table, by_col = _compute_deletion_targets(state)
    state["records_to_delete_by_table"]  = by_table
    state["records_to_delete_by_column"] = by_col
    kb_log.info(
        "[SUB-PATH C] DONE — records_to_delete_by_table=%s (%d)  records_to_delete_by_column=%s (%d)",
        by_table, len(by_table), by_col, len(by_col),
    )

    kb_log.info(
        "[DDL_SUB_PATHS] EXIT — table_ann=%d  col_ann=%d  rel_ann=%d  delete_tables=%s  delete_cols=%s",
        len(state["table_annotations"]), len(state["column_annotations"]),
        len(state["relationship_annotations"]), by_table, by_col,
    )
    logger.info(
        "ddl_sub_paths_node: %d table_ann, %d col_ann, %d rel_ann | delete: %d tables, %d cols",
        len(state["table_annotations"]), len(state["column_annotations"]),
        len(state["relationship_annotations"]), len(by_table), len(by_col),
    )
    return state
