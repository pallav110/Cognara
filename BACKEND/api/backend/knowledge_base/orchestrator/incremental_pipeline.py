"""
Incremental Pipeline (ddl_update mode)

Graph topology:
  agent0 → ddl_sub_paths → sop_scope_check → graph_builder_temp
         → table_recs_scoped
         → [agent4-9 parallel] → agent10 → agent12
         → graph_persist_final → kb_persist_final
         → prepare_value_sampling_columns → value_sampling → END
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from knowledge_base.hitl.schemas import RunPlan

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Table recommendations node (scoped to new_table_names only)
# ---------------------------------------------------------------------------

async def _patch_connection_prefs_node(state: Dict[str, Any]) -> Dict[str, Any]:
    """Patch new columns and joins to connection_table_preferences after graph build.
    
    This runs BEFORE table_recs_scoped so that even if no new tables exist,
    the new column and join data are synced to the database.
    Opens its own DB session if state["db"] is None.
    """
    import logging as _logging
    from sqlalchemy import select
    from models import ConnectionTablePreference

    company_code    = state.get("company_code", "")
    connection_id   = state.get("connection_id")
    db              = state.get("db")
    kb_log = _logging.getLogger(f"kb_run.{company_code}")

    col_anns = state.get("column_annotations", [])
    rel_anns = state.get("relationship_annotations", [])

    kb_log.info(
        "[PATCH_CONN_PREFS] ENTER — connection_id=%s  col_ann=%d  rel_ann=%d  has_db=%s",
        connection_id, len(col_anns), len(rel_anns), db is not None,
    )

    if not (connection_id and (col_anns or rel_anns)):
        kb_log.info("[PATCH_CONN_PREFS] SKIP — missing connection_id or annotations")
        return state

    try:
        # Open DB session if not provided
        _own_db = False
        if not db:
            from config.database import db_manager as _db_manager
            db = await _db_manager.SessionLocal().__aenter__()
            _own_db = True
            kb_log.info("[PATCH_CONN_PREFS] Opened own DB session")

        # Patch joins for new relationships
        if rel_anns:
            from knowledge_base.orchestrator.langgraph_pipeline import (
                _patch_joins_json_for_new_relationships,
            )
            await _patch_joins_json_for_new_relationships(
                connection_id=connection_id,
                relationship_annotations=rel_anns,
                db=db,
            )
            kb_log.info("[PATCH_CONN_PREFS] Patched joins_json for %d relationships", len(rel_anns))

        # Patch columns for new columns
        if col_anns:
            from knowledge_base.orchestrator.langgraph_pipeline import (
                _patch_columns_json_for_changed_tables,
            )
            await _patch_columns_json_for_changed_tables(
                connection_id=connection_id,
                column_annotations=col_anns,
                deleted_columns={},
                db=db,
            )
            kb_log.info("[PATCH_CONN_PREFS] Patched columns_json for %d columns", len(col_anns))

        kb_log.info("[PATCH_CONN_PREFS] COMPLETE")
    except Exception as exc:
        kb_log.error("[PATCH_CONN_PREFS] FAILED: %s", exc, exc_info=True)
        logger.error("_patch_connection_prefs_node failed: %s", exc, exc_info=True)
    finally:
        if _own_db and db:
            await db.__aexit__(None, None, None)
            kb_log.info("[PATCH_CONN_PREFS] Closed own DB session")

    return state


async def _table_recs_scoped_node(state: Dict[str, Any]) -> Dict[str, Any]:
    """Run table recommendations for new_table_names only.

    Existing tables already have scores from the previous run.
    Deleted and column-changed tables are excluded — only genuinely new
    tables have no existing recommendation score and need the full pass.
    """
    import logging as _logging

    company_code    = state.get("company_code", "")
    new_table_names = state.get("new_table_names", [])
    kb_log = _logging.getLogger(f"kb_run.{company_code}")

    kb_log.info(
        "[TABLE_RECS_SCOPED] ENTER — new_table_names=%s  "
        "table_annotations=%d  column_annotations=%d  relationship_annotations=%d",
        new_table_names,
        len(state.get("table_annotations", [])),
        len(state.get("column_annotations", [])),
        len(state.get("relationship_annotations", [])),
    )

    if not new_table_names:
        kb_log.info("[TABLE_RECS_SCOPED] SKIP — no new tables")
        logger.info("_table_recs_scoped_node: no new tables — skipping recommendations")
        state["table_recommendations"] = []
        state["table_recommendations_debug"] = ["Skipped: no new tables in ddl_update"]
        return state

    if not state.get("user") or not state.get("connection"):
        kb_log.warning("[TABLE_RECS_SCOPED] SKIP — no user or connection in state")
        logger.warning("_table_recs_scoped_node: skipped — no user or connection in state")
        state["table_recommendations"] = []
        state["table_recommendations_debug"] = ["Skipped: no user or connection provided"]
        return state

    user         = state["user"]
    connection   = state["connection"]
    db           = state.get("db")

    kb_log.info(
        "[TABLE_RECS_SCOPED] Running recommendations for %d new table(s): %s",
        len(new_table_names), new_table_names,
    )

    try:
        from services.table_recommendation_service import recommend_tables, refresh_connection_table_preferences
        from config.database import db_manager as _db_manager

        table_annotations        = state.get("table_annotations", [])
        column_annotations       = state.get("column_annotations", [])
        relationship_annotations = state.get("relationship_annotations", [])

        async def _run_with_db(_db):
            recs, debug_logs = await recommend_tables(
                db=_db,
                user=user,
                connection=connection,
                company_code=company_code,
                enrich_with_annotations=True,
                table_annotations=table_annotations,
                column_annotations=column_annotations,
                relationship_annotations=relationship_annotations,
                # Scope to new tables only
                table_filter=new_table_names,
            )
            saved_recs, save_logs = await refresh_connection_table_preferences(
                db=_db,
                user=user,
                connection=connection,
                company_code=company_code,
                recommendations=recs,
            )
            return recs, debug_logs + save_logs

        if db:
            recommendations, all_logs = await _run_with_db(db)
        else:
            async with _db_manager.SessionLocal() as _own_db:
                recommendations, all_logs = await _run_with_db(_own_db)

        state["table_recommendations"]       = recommendations
        state["table_recommendations_debug"] = all_logs
        kb_log.info(
            "[TABLE_RECS_SCOPED] DONE — %d recommendations saved for %d new table(s)",
            len(recommendations), len(new_table_names),
        )
        logger.info(
            "_table_recs_scoped_node: %d recommendations for %d new tables",
            len(recommendations), len(new_table_names),
        )
    except Exception as exc:
        kb_log.error("[TABLE_RECS_SCOPED] FAILED: %s", exc, exc_info=True)
        logger.error("_table_recs_scoped_node failed: %s", exc, exc_info=True)
        state["table_recommendations"] = []
        state["table_recommendations_debug"] = [f"Error: {exc}"]

    return state


# ---------------------------------------------------------------------------
# Value-sampling prep (ddl_update has no agent1/agent2 pass, so state["columns"]
# — the agent2-shaped list value_sampling reads — never gets populated here.
# Build it from the already-parsed DDL, scoped to only the tables this
# ddl_update actually touched, so we don't re-sample the whole schema on
# every incremental run.)
# ---------------------------------------------------------------------------

async def _prepare_value_sampling_columns_node(state: Dict[str, Any]) -> Dict[str, Any]:
    from knowledge_base.agents.agent2_columns import agent2a_column_profiler

    parsed_tables = state.get("parsed_tables") or []
    affected_tables = set(state.get("affected_tables") or [])

    if not parsed_tables or not affected_tables:
        state["columns"] = []
        return state

    scoped_tables = [t for t in parsed_tables if t.get("table_name") in affected_tables]
    profiled = agent2a_column_profiler({"tables": scoped_tables})
    state["columns"] = profiled.get("columns", [])
    logger.info(
        "_prepare_value_sampling_columns_node: %d column(s) across %d affected table(s)",
        len(state["columns"]), len(scoped_tables),
    )
    return state


# ---------------------------------------------------------------------------
# Pipeline builder
# ---------------------------------------------------------------------------

def build_incremental_pipeline():
    """Build and compile the ddl_update LangGraph pipeline."""
    from langgraph.graph import StateGraph, END

    from knowledge_base.orchestrator.langgraph_pipeline import (
        PipelineState,
        _timed_node,
        _wrap_sequential_agent,
        _wrap_triggered_agent,
        _wrap_always_agent,
        _dispatch_semantic_agents,
        _route_after_agent0,
        _graph_persist_final,
        _kb_persist_final,
        _value_sampling_node,
    )
    from knowledge_base.agents.agent0_capability import agent0_capability_detector
    from knowledge_base.agents.agent4_constraints import agent4_constraints
    from knowledge_base.agents.agent5_metrics import agent5_metrics
    from knowledge_base.agents.agent6_derived_logic import agent6_derived_logic
    from knowledge_base.agents.agent7_business_rules import agent7_business_rules
    from knowledge_base.agents.agent8_role_mapping import agent8_role_mapping
    from knowledge_base.agents.agent9_flows import agent9_flows
    from knowledge_base.agents.agent10_kpis import agent10_kpis
    from knowledge_base.agents.agent12_validation import agent12_validation
    from knowledge_base.graph.build_graph import build_temp_graph
    from knowledge_base.orchestrator.ddl_update_subpaths import ddl_sub_paths_node
    from knowledge_base.orchestrator.sop_scope import sop_scope_check

    agent4_w = _wrap_triggered_agent(agent4_constraints,    "constraints",   "constraints",   "Agent4")
    agent5_w = _wrap_triggered_agent(agent5_metrics,        "metrics",       "metrics",       "Agent5")
    agent6_w = _wrap_triggered_agent(agent6_derived_logic,  "derived_logic", "derivedlogic",  "Agent6")
    agent7_w = _wrap_triggered_agent(agent7_business_rules, "business_rules","businessrules", "Agent7")
    agent8_w = _wrap_always_agent(agent8_role_mapping, "rolemappings", "Agent8")
    agent9_w = _wrap_always_agent(agent9_flows,        "flows",        "Agent9")

    sg = StateGraph(PipelineState)

    sg.add_node("agent0",             _timed_node(_wrap_sequential_agent(agent0_capability_detector, "Agent0"),    "agent0"))
    sg.add_node("ddl_sub_paths",      _timed_node(_wrap_sequential_agent(ddl_sub_paths_node,          "DDLSubs"),   "ddl_sub_paths"))
    sg.add_node("sop_scope_check",    _timed_node(_wrap_sequential_agent(sop_scope_check,             "SOPScope"),  "sop_scope_check"))
    sg.add_node("graph_builder_temp", _timed_node(_wrap_sequential_agent(build_temp_graph,            "GraphTemp"), "graph_builder_temp"))
    sg.add_node("patch_conn_prefs",   _timed_node(_wrap_sequential_agent(_patch_connection_prefs_node, "PatchPrefs"), "patch_conn_prefs"))
    sg.add_node("table_recs_scoped",  _timed_node(_wrap_sequential_agent(_table_recs_scoped_node,     "TableRecs"), "table_recs_scoped"))
    sg.add_node("agent4",  _timed_node(agent4_w, "agent4"))
    sg.add_node("agent5",  _timed_node(agent5_w, "agent5"))
    sg.add_node("agent6",  _timed_node(agent6_w, "agent6"))
    sg.add_node("agent7",  _timed_node(agent7_w, "agent7"))
    sg.add_node("agent8",  _timed_node(agent8_w, "agent8"))
    sg.add_node("agent9",  _timed_node(agent9_w, "agent9"))
    sg.add_node("agent10",             _timed_node(_wrap_sequential_agent(agent10_kpis, "Agent10", own_accumulator_keys=("kpis",)), "agent10"))
    sg.add_node("agent12",             _timed_node(_wrap_sequential_agent(agent12_validation,   "Agent12"),    "agent12"))
    sg.add_node("graph_persist_final", _timed_node(_wrap_sequential_agent(_graph_persist_final, "GraphFinal"), "graph_persist_final"))
    sg.add_node("kb_persist_final",    _timed_node(_wrap_sequential_agent(_kb_persist_final,    "KBFinal"),    "kb_persist_final"))
    sg.add_node("prepare_value_sampling_columns", _timed_node(
        _wrap_sequential_agent(_prepare_value_sampling_columns_node, "PrepareValueSamplingColumns"),
        "prepare_value_sampling_columns",
    ))
    sg.add_node("value_sampling",      _timed_node(_wrap_sequential_agent(_value_sampling_node, "ValueSampling"), "value_sampling"))

    sg.set_entry_point("agent0")
    sg.add_conditional_edges("agent0", _route_after_agent0, {"halt": END, "continue": "ddl_sub_paths"})
    sg.add_edge("ddl_sub_paths",      "sop_scope_check")
    sg.add_edge("sop_scope_check",    "graph_builder_temp")
    sg.add_edge("graph_builder_temp", "patch_conn_prefs")
    sg.add_edge("patch_conn_prefs",   "table_recs_scoped")

    sg.add_conditional_edges(
        "table_recs_scoped",
        _dispatch_semantic_agents,
    )

    for a in ["agent4", "agent5", "agent6", "agent7", "agent8", "agent9"]:
        sg.add_edge(a, "agent10")

    sg.add_edge("agent10",             "agent12")
    sg.add_edge("agent12",             "graph_persist_final")
    sg.add_edge("graph_persist_final", "kb_persist_final")
    sg.add_edge("kb_persist_final",    "prepare_value_sampling_columns")
    sg.add_edge("prepare_value_sampling_columns", "value_sampling")
    sg.add_edge("value_sampling",      END)

    return sg.compile()


# ---------------------------------------------------------------------------
# Governed Incremental Run (RunPlan) Functions
# ---------------------------------------------------------------------------

def _extract_columns_spec_map(cols: Any) -> Dict[str, Any]:
    """Helper to extract {column_name: column_metadata_spec} from column definitions."""
    cols_map = {}
    if isinstance(cols, list):
        for c in cols:
            if isinstance(c, dict):
                c_name = c.get("column_name") or c.get("name") or c.get("columnname")
                if c_name:
                    c_type = str(c.get("data_type") or c.get("type") or "").lower()
                    c_null = str(bool(c.get("nullable", True))).lower()
                    cols_map[c_name] = f"{c_type}:{c_null}"
            elif isinstance(c, str):
                cols_map[c] = "text:true"
    elif isinstance(cols, dict):
        for c_name, c_val in cols.items():
            cols_map[c_name] = str(c_val)
    return cols_map


def _extract_table_columns_map(snapshot: Dict[str, Any] | None) -> Dict[str, Dict[str, Any]]:
    """Normalizes schema snapshot format into {table_name: {column_name: column_metadata_spec}}."""
    if not snapshot or not isinstance(snapshot, dict):
        return {}

    result: Dict[str, Dict[str, Any]] = {}

    # Case 1: Snapshot wrapped with a "tables" envelope (List or Dict format)
    if "tables" in snapshot:
        tables_data = snapshot["tables"]
        if isinstance(tables_data, list):
            for tbl in tables_data:
                if isinstance(tbl, dict):
                    t_name = tbl.get("tablename") or tbl.get("name") or tbl.get("table_name")
                    if t_name:
                        cols = tbl.get("columns") or tbl.get("structureddata", {}).get("columns") or []
                        result[t_name] = _extract_columns_spec_map(cols)
        elif isinstance(tables_data, dict):
            for t_name, tbl in tables_data.items():
                if isinstance(tbl, dict):
                    cols = tbl.get("columns") or tbl.get("structureddata", {}).get("columns") or []
                    result[t_name] = _extract_columns_spec_map(cols)
                elif isinstance(tbl, list):
                    result[t_name] = _extract_columns_spec_map(tbl)
                else:
                    result[t_name] = {}

    # Case 2: Top-level dict where keys are direct table names (legacy format)
    non_table_keys = {
        "tables", "version", "schema_version", "dialect",
        "foreign_keys", "relationships", "categorical_profiles",
        "documents", "document_manifest", "indexes", "views"
    }

    for t_name, t_val in snapshot.items():
        if t_name in non_table_keys or t_name in result:
            continue
        if isinstance(t_val, dict):
            cols = t_val.get("columns") or t_val.get("structureddata", {}).get("columns") or []
            result[t_name] = _extract_columns_spec_map(cols)
        elif isinstance(t_val, list):
            if t_val and isinstance(t_val[0], str):
                result[t_name] = _extract_columns_spec_map(t_val)

    return result


def _extract_schema_relationships(snapshot: Dict[str, Any] | None) -> Dict[tuple[str, str, str, str], Dict[str, str]]:
    """Normalize top-level and table-embedded foreign keys by endpoint."""
    if not isinstance(snapshot, dict):
        return {}

    relationships: Dict[tuple[str, str, str, str], Dict[str, str]] = {}

    def add(left_table: Any, left_column: Any, right_table: Any, right_column: Any) -> None:
        values = tuple(str(v or "").strip() for v in (left_table, left_column, right_table, right_column))
        if not all(values):
            return
        key = tuple(v.casefold() for v in values)
        relationships[key] = {
            "left_table": values[0],
            "left_column": values[1],
            "right_table": values[2],
            "right_column": values[3],
        }

    for rel in (snapshot.get("foreign_keys") or []) + (snapshot.get("relationships") or []):
        if not isinstance(rel, dict):
            continue
        left_columns = rel.get("left_columns") or [rel.get("left_column") or rel.get("column")]
        right_columns = rel.get("right_columns") or [rel.get("right_column") or rel.get("ref_column")]
        if isinstance(left_columns, str):
            left_columns = [left_columns]
        if isinstance(right_columns, str):
            right_columns = [right_columns]
        for left_column, right_column in zip(left_columns, right_columns):
            add(
                rel.get("left_table") or rel.get("table"),
                left_column,
                rel.get("right_table") or rel.get("ref_table"),
                right_column,
            )

    tables = snapshot.get("tables")
    if tables is None:
        table_items = (
            (name, value)
            for name, value in snapshot.items()
            if isinstance(value, dict)
        )
    elif isinstance(tables, dict):
        table_items = tables.items()
    else:
        table_items = (
            (
                table.get("tablename") or table.get("table_name") or table.get("name"),
                table,
            )
            for table in (tables or [])
            if isinstance(table, dict)
        )
    for table_name, table in table_items:
        if not isinstance(table, dict):
            continue
        for rel in table.get("foreign_keys", []) or []:
            if not isinstance(rel, dict):
                continue
            add(
                table_name,
                rel.get("column") or rel.get("left_column"),
                rel.get("ref_table") or rel.get("right_table"),
                rel.get("ref_column") or rel.get("right_column"),
            )

    return relationships


def diff_schema_relationships(
    prev_snapshot: Dict[str, Any] | None,
    incoming_snapshot: Dict[str, Any] | None,
) -> List[Dict[str, str]]:
    """Return added and removed FK endpoints; an endpoint edit is remove + add."""
    previous = _extract_schema_relationships(prev_snapshot)
    incoming = _extract_schema_relationships(incoming_snapshot)
    return [
        {**previous[key], "change": "removed"} for key in sorted(previous.keys() - incoming.keys())
    ] + [
        {**incoming[key], "change": "added"} for key in sorted(incoming.keys() - previous.keys())
    ]


def diff_schema_snapshots(
    prev_snapshot: Dict[str, Any] | None,
    incoming_snapshot: Dict[str, Any] | None,
) -> tuple[set[str], dict[str, set[str]], set[str], dict[str, set[str]]]:
    """Diff two schema snapshots canonically.

    Returns:
        (changed_tables, changed_columns, deleted_tables, deleted_columns)
    """
    prev_map = _extract_table_columns_map(prev_snapshot)
    inc_map = _extract_table_columns_map(incoming_snapshot)

    prev_tables = set(prev_map.keys())
    inc_tables = set(inc_map.keys())

    deleted_tables = prev_tables - inc_tables
    new_tables = inc_tables - prev_tables

    changed_tables = set(new_tables)
    changed_columns: dict[str, set[str]] = {}
    deleted_columns: dict[str, set[str]] = {}

    for t in new_tables:
        changed_columns[t] = set(inc_map[t].keys())

    common_tables = prev_tables & inc_tables
    for t in common_tables:
        prev_cols = prev_map[t]
        inc_cols = inc_map[t]

        prev_col_names = set(prev_cols.keys())
        inc_col_names = set(inc_cols.keys())

        del_cols = prev_col_names - inc_col_names
        if del_cols:
            deleted_columns[t] = del_cols

        new_cols = inc_col_names - prev_col_names
        modified_cols = {c for c in (prev_col_names & inc_col_names) if prev_cols[c] != inc_cols[c]}

        changed_cols = new_cols | modified_cols
        if changed_cols:
            changed_columns[t] = changed_cols
            changed_tables.add(t)

    return changed_tables, changed_columns, deleted_tables, deleted_columns


def _document_hashes_by_name(incoming_document_manifest: Any) -> dict[str, str]:
    hashes: dict[str, str] = {}
    if isinstance(incoming_document_manifest, dict):
        return {str(name): str(value) for name, value in incoming_document_manifest.items()}
    if not isinstance(incoming_document_manifest, list):
        return hashes
    for index, item in enumerate(incoming_document_manifest):
        if isinstance(item, str):
            hashes[f"document_{index}"] = item
            continue
        if not isinstance(item, dict):
            continue
        value = item.get("hash") or item.get("content_hash") or item.get("md5") or item.get("doc_hash")
        if not value:
            continue
        name = item.get("file_name") or item.get("filename") or item.get("name") or f"document_{index}"
        hashes[str(name)] = str(value)
    return hashes


def diff_document_hashes(
    prev_doc_hashes: Any,
    incoming_document_manifest: Any,
) -> tuple[set[str], set[str]]:
    """Diff document content hashes.

    Returns:
        (changed_document_hashes, deleted_document_hashes)
    """
    prev_hashes: set[str] = set()
    if isinstance(prev_doc_hashes, dict):
        prev_hashes = set(str(v) for v in prev_doc_hashes.values())
    elif isinstance(prev_doc_hashes, (list, set)):
        prev_hashes = set(str(v) for v in prev_doc_hashes)

    incoming_by_name = _document_hashes_by_name(incoming_document_manifest)
    inc_hashes = set(incoming_by_name.values())
    if isinstance(incoming_document_manifest, set):
        inc_hashes = set(str(v) for v in incoming_document_manifest)

    changed_hashes = inc_hashes - prev_hashes
    deleted_hashes = prev_hashes - inc_hashes

    return changed_hashes, deleted_hashes


async def compute_run_plan(
    db: Any,
    company_code: str,
    connection_id: int,
    schema_snapshot: Dict[str, Any] | None = None,
    document_manifest: Any = None,
    run_id: str | None = None,
    value_grounding_enabled: bool | None = None,
) -> RunPlan:
    """Canonical algorithm to compute RunPlan from incoming schema snapshot & document manifest."""
    import json
    from sqlalchemy import select
    from models import KBPipelineState, KBPipelineRun, KBKnowledgeEntity, KBKnowledgeRelationship, KBKnowledgeRule
    if run_id and (schema_snapshot is None or document_manifest is None):
        stmt_run = select(KBPipelineRun).where(KBPipelineRun.run_id == run_id)
        res_run = await db.execute(stmt_run)
        run_row = res_run.scalar_one_or_none()
        if run_row:
            if schema_snapshot is None and run_row.schema_snapshot_json:
                try:
                    schema_snapshot = json.loads(run_row.schema_snapshot_json)
                except Exception:
                    schema_snapshot = {}
            if document_manifest is None and run_row.document_manifest_json:
                try:
                    document_manifest = json.loads(run_row.document_manifest_json)
                except Exception:
                    document_manifest = []

    schema_snapshot = schema_snapshot or {}
    from knowledge_base.governance.utils import compute_schema_fingerprint
    schema_fp = compute_schema_fingerprint(schema_snapshot)
    incoming_doc_hashes = _document_hashes_by_name(document_manifest)

    # Load prior completed pipeline state
    stmt = select(KBPipelineState).where(
        KBPipelineState.company_code == company_code,
        KBPipelineState.connection_id == connection_id,
    )
    res = await db.execute(stmt)
    prev_state = res.scalar_one_or_none()

    if not prev_state or not prev_state.snapshot:
        all_tables = list(_extract_table_columns_map(schema_snapshot).keys())
        return RunPlan(
            mode="fresh",
            schema_fingerprint=schema_fp,
            changed_tables=set(all_tables),
            new_tables=all_tables,
            changed_document_hashes=set(incoming_doc_hashes.values()),
            new_doc_hashes=incoming_doc_hashes,
            snapshot=schema_snapshot,
        )

    previous_schema_map = _extract_table_columns_map(prev_state.snapshot)
    incoming_schema_map = _extract_table_columns_map(schema_snapshot)
    changed_tables, changed_columns, deleted_tables, deleted_columns = diff_schema_snapshots(
        prev_state.snapshot, schema_snapshot
    )
    new_tables = set(incoming_schema_map) - set(previous_schema_map)
    new_columns = {
        table: set(columns) - set(previous_schema_map.get(table, {}))
        for table, columns in incoming_schema_map.items()
        if set(columns) - set(previous_schema_map.get(table, {}))
    }
    modified_columns = {
        table: {
            column
            for column in set(columns) & set(previous_schema_map.get(table, {}))
            if columns[column] != previous_schema_map[table][column]
        }
        for table, columns in incoming_schema_map.items()
    }
    modified_columns = {table: columns for table, columns in modified_columns.items() if columns}
    changed_relationships = diff_schema_relationships(prev_state.snapshot, schema_snapshot)
    changed_doc_hashes, deleted_doc_hashes = diff_document_hashes(
        prev_state.doc_hashes, document_manifest
    )

    if changed_tables or deleted_tables or changed_columns or deleted_columns or changed_relationships:
        mode = "ddl_update"
        logger.info(
            "[VALUE_UPDATE][plan] mode=ddl_update company=%s connection_id=%s "
            "changed_tables=%s deleted_tables=%s changed_columns=%s deleted_columns=%s",
            company_code, connection_id,
            sorted(changed_tables), sorted(deleted_tables),
            {t: sorted(c) for t, c in changed_columns.items()},
            {t: sorted(c) for t, c in deleted_columns.items()},
        )
    elif changed_doc_hashes or deleted_doc_hashes:
        mode = "doc_update"
        logger.info(
            "[VALUE_UPDATE][plan] mode=doc_update company=%s connection_id=%s "
            "changed_doc_hashes=%d deleted_doc_hashes=%d",
            company_code, connection_id, len(changed_doc_hashes), len(deleted_doc_hashes),
        )
    else:
        # Schema + docs unchanged: data-only value drift is invisible to the
        # schema fingerprint. When value grounding is on, route to value_update
        # so kb_values can be re-sampled (fingerprint skip keeps it cheap).
        if value_grounding_enabled is None:
            from config.settings import ENABLE_VALUE_GROUNDING
            value_grounding_enabled = bool(ENABLE_VALUE_GROUNDING)
        mode = "value_update" if value_grounding_enabled else "no_op"
        logger.info(
            "[VALUE_UPDATE][plan] schema+docs unchanged → mode=%s "
            "company=%s connection_id=%s persisted_value_grounding_enabled=%s schema_fp=%s",
            mode, company_code, connection_id, value_grounding_enabled, schema_fp[:16],
        )

    from knowledge_base.governance.dependency_graph import load_dependency_graph

    dep_graph = await load_dependency_graph(
        db, company_code=company_code, connection_id=connection_id, run_id=run_id or ""
    )

    all_current_keys: set[str] = set()
    for model in (KBKnowledgeEntity, KBKnowledgeRelationship, KBKnowledgeRule):
        q = select(model.record_key).where(
            model.company_code == company_code,
            model.connection_id == connection_id,
            model.is_current == 1,
            model.governance_state == "approved",
        )
        res_keys = await db.execute(q)
        all_current_keys.update(res_keys.scalars().all())

    from knowledge_base.governance.utils import generate_entity_key, generate_relationship_key

    directly_affected: set[str] = set()
    propagation_seeds: set[str] = set()

    # A table description changes whenever its shape changes. Only a deleted
    # table propagates through every child; a new/modified column must not stale
    # unrelated metrics on the same table.
    for table in changed_tables | deleted_tables:
        directly_affected.add(generate_entity_key("table", table))
    for table in deleted_tables:
        propagation_seeds.add(generate_entity_key("table", table))

    for table, columns in {**modified_columns, **deleted_columns}.items():
        for column in columns:
            key = generate_entity_key("column", table, column)
            directly_affected.add(key)
            propagation_seeds.add(key)

    for relationship in changed_relationships:
        rel_key = generate_relationship_key(
            relationship["left_table"],
            relationship["left_column"],
            relationship["right_table"],
            relationship["right_column"],
        )
        directly_affected.add(rel_key)
        propagation_seeds.add(rel_key)

    if changed_doc_hashes or deleted_doc_hashes:
        q_rules = select(KBKnowledgeRule).where(
            KBKnowledgeRule.company_code == company_code,
            KBKnowledgeRule.connection_id == connection_id,
            KBKnowledgeRule.is_current == 1,
        )
        r_rules = await db.execute(q_rules)
        for r in r_rules.scalars().all():
            claims = r.source_claim_ids_json or []
            if any(h in str(claims) for h in (changed_doc_hashes | deleted_doc_hashes)):
                directly_affected.add(r.record_key)

    affected_record_keys = directly_affected | dep_graph.descendants(propagation_seeds)
    reused_record_keys = all_current_keys - affected_record_keys

    new_tables_list = sorted(new_tables)
    del_tables_list = list(deleted_tables)
    new_cols_dict = {t: sorted(cols) for t, cols in new_columns.items()}
    del_cols_dict = {t: list(cols) for t, cols in deleted_columns.items()}

    if mode == "ddl_update":
        affected_tables = sorted(
            set(changed_tables) | set(deleted_tables)
            | set(changed_columns.keys()) | set(deleted_columns.keys())
            | {
                relationship[side]
                for relationship in changed_relationships
                for side in ("left_table", "right_table")
            }
        )
    elif mode == "value_update":
        # Full connection re-sample scope — per-table narrowing happens after
        # live fingerprints are compared inside execute_value_update_run.
        affected_tables = sorted(_extract_table_columns_map(schema_snapshot).keys())
    else:
        affected_tables = []

    plan = RunPlan(
        mode=mode,
        schema_fingerprint=schema_fp,
        changed_tables=changed_tables,
        changed_columns=changed_columns,
        modified_columns=modified_columns,
        deleted_tables=deleted_tables,
        deleted_columns=deleted_columns,
        changed_relationships=changed_relationships,
        changed_document_hashes=changed_doc_hashes,
        deleted_document_hashes=deleted_doc_hashes,
        affected_record_keys=affected_record_keys,
        reused_record_keys=reused_record_keys,
        new_tables=new_tables_list,
        new_columns=new_cols_dict,
        new_doc_hashes={
            name: value
            for name, value in incoming_doc_hashes.items()
            if value in changed_doc_hashes
        },
        deleted_doc_hashes=sorted(deleted_doc_hashes),
        affected_tables=affected_tables,
        snapshot=schema_snapshot,
    )
    logger.info(
        "[VALUE_UPDATE][plan] DONE mode=%s affected_tables(%d)=%s "
        "affected_record_keys=%d reused_record_keys=%d",
        mode, len(affected_tables), affected_tables,
        len(affected_record_keys), len(reused_record_keys),
    )
    return plan


async def handle_deletions_and_stale_records(
    db: Any,
    company_code: str,
    connection_id: int,
    run_id: str,
    plan: RunPlan,
) -> int:
    """Mark every impacted current record stale; retained for compatibility."""
    rows = await _mark_impacted_records_stale(
        db, company_code, connection_id, run_id, plan
    )
    return len(rows)


async def _mark_impacted_records_stale(
    db: Any,
    company_code: str,
    connection_id: int,
    run_id: str,
    plan: RunPlan,
) -> List[Any]:
    if not plan.affected_record_keys:
        return []
    if plan.mode not in {"ddl_update", "doc_update"}:
        return []

    from sqlalchemy import select
    from models import KBKnowledgeEntity, KBKnowledgeRelationship, KBKnowledgeRule
    from knowledge_base.governance.utils import safe_json_dumps

    stale_rows: List[Any] = []
    reason = (
        "A source schema table, column, relationship, or document changed; "
        "regeneration and approval are required"
    )
    for model in (KBKnowledgeEntity, KBKnowledgeRelationship, KBKnowledgeRule):
        rows = (
            await db.execute(
                select(model).where(
                    model.company_code == company_code,
                    model.connection_id == connection_id,
                    model.is_current == 1,
                    model.record_key.in_(plan.affected_record_keys),
                )
            )
        ).scalars().all()
        for row in rows:
            row.governance_state = "stale"
            row.approval_status = "stale"
            row.resolution_json = safe_json_dumps({
                "reason": reason,
                "run_id": run_id,
                "risk": "high",
                "required_action": "regenerate_and_reapprove",
            })
            stale_rows.append(row)
    return stale_rows


def _example_sql_touches_schema_impact(sql: str, plan: RunPlan) -> bool:
    """Use SQL AST references to invalidate only examples touched by the DDL."""
    import sqlglot
    from sqlglot import exp

    if not (sql or "").strip():
        return False

    try:
        tree = sqlglot.parse_one(sql)
    except Exception:
        # An approved example that cannot be parsed cannot be proven safe.
        return True

    aliases: Dict[str, str] = {}
    referenced_tables: set[str] = set()
    for table in tree.find_all(exp.Table):
        name = str(table.name or "").casefold()
        if not name:
            continue
        referenced_tables.add(name)
        aliases[str(table.alias_or_name or name).casefold()] = name

    deleted_tables = {str(table).casefold() for table in plan.deleted_tables}
    if referenced_tables & deleted_tables:
        return True

    shape_changed_tables = {
        str(table).casefold()
        for mapping in (plan.new_columns, plan.modified_columns, plan.deleted_columns)
        for table in mapping
    }
    for star in tree.find_all(exp.Star):
        parent = star.parent
        qualifier = (
            str(parent.table or "").casefold()
            if isinstance(parent, exp.Column)
            else ""
        )
        if qualifier:
            if aliases.get(qualifier, qualifier) in shape_changed_tables:
                return True
        elif referenced_tables & shape_changed_tables:
            return True

    impacted_columns = {
        (str(table).casefold(), str(column).casefold())
        for mapping in (plan.modified_columns, plan.deleted_columns)
        for table, columns in mapping.items()
        for column in columns
    }
    for column in tree.find_all(exp.Column):
        name = str(column.name or "").casefold()
        qualifier = str(column.table or "").casefold()
        if qualifier and (aliases.get(qualifier, qualifier), name) in impacted_columns:
            return True
        if not qualifier and any(
            table in referenced_tables and impacted_column == name
            for table, impacted_column in impacted_columns
        ):
            return True

    for relationship in plan.changed_relationships:
        endpoints = {
            str(relationship.get("left_table") or "").casefold(),
            str(relationship.get("right_table") or "").casefold(),
        }
        if endpoints <= referenced_tables:
            return True
    return False


async def apply_schema_impact(
    db: Any,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    plan: RunPlan,
) -> Dict[str, int]:
    """Atomically stale records/examples and queue vector/evaluation cleanup."""
    if plan.mode != "ddl_update":
        return {
            "stale_records": 0,
            "vector_deletes_queued": 0,
            "examples_invalidated": 0,
            "evaluations_queued": 0,
            "value_vectors_deleted": 0,
        }

    from sqlalchemy import select
    from models import (
        AdminQueryTrainingExample,
        KBEvaluationRerunQueue,
        KBPipelineRun,
        KBVectorOutbox,
    )
    from knowledge_base.governance.publication_service import (
        enqueue_vector_outbox_for_promoted_rows,
        rebuild_graph_projection,
    )
    from knowledge_base.governance.utils import safe_json_dumps, safe_json_loads

    existing_queue = (
        await db.execute(
            select(KBEvaluationRerunQueue).where(
                KBEvaluationRerunQueue.run_id == run_id
            )
        )
    ).scalar_one_or_none()
    stale_rows: List[Any] = []
    vector_count = 0
    graph_version = ""
    invalidated_example_ids: List[int] = []

    if existing_queue is not None:
        invalidated_example_ids = (
            safe_json_loads(existing_queue.invalidated_example_ids_json, default=[]) or []
        )
        run = (
            await db.execute(
                select(KBPipelineRun).where(KBPipelineRun.run_id == run_id)
            )
        ).scalar_one_or_none()
        graph_version = run.graph_version if run and run.graph_version else ""
        vector_count = len(
            (
                await db.execute(
                    select(KBVectorOutbox.id).where(
                        KBVectorOutbox.run_id == run_id,
                        KBVectorOutbox.operation == "delete",
                        KBVectorOutbox.status == "pending",
                    )
                )
            ).scalars().all()
        )
    else:
        stale_rows = await _mark_impacted_records_stale(
            db, company_code, connection_id, run_id, plan
        )
        vector_count = await enqueue_vector_outbox_for_promoted_rows(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            promoted_rows=[],
            stale_rows=stale_rows,
        )
        if stale_rows:
            run = (
                await db.execute(
                    select(KBPipelineRun).where(KBPipelineRun.run_id == run_id)
                )
            ).scalar_one_or_none()
            if run is not None:
                graph_version, _ = await rebuild_graph_projection(
                    db, run=run, update_pipeline_artifact_status=False
                )

        examples = (
            await db.execute(
                select(AdminQueryTrainingExample).where(
                    AdminQueryTrainingExample.company_id == company_code,
                    AdminQueryTrainingExample.connection_id == connection_id,
                    AdminQueryTrainingExample.is_active == 1,
                )
            )
        ).scalars().all()
        for example in examples:
            if _example_sql_touches_schema_impact(example.sql_query, plan):
                example.is_active = 0
                invalidated_example_ids.append(example.id)

        all_changed_columns: Dict[str, set[str]] = {}
        for mapping in (plan.changed_columns, plan.deleted_columns):
            for table, columns in mapping.items():
                all_changed_columns.setdefault(table, set()).update(columns)

        db.add(
            KBEvaluationRerunQueue(
                company_code=company_code,
                connection_id=connection_id,
                run_id=run_id,
                impacted_record_keys_json=safe_json_dumps(sorted(plan.affected_record_keys)),
                affected_tables_json=safe_json_dumps(sorted(plan.affected_tables)),
                affected_columns_json=safe_json_dumps(
                    {table: sorted(columns) for table, columns in all_changed_columns.items()}
                ),
                affected_relationships_json=safe_json_dumps(plan.changed_relationships),
                invalidated_example_ids_json=safe_json_dumps(invalidated_example_ids),
            )
        )
        await db.commit()

    if graph_version:
        try:
            from nlsql.agent_core.graph_join_planner import invalidate_graph_cache

            invalidate_graph_cache(
                company_code=company_code,
                connection_id=connection_id,
                graph_version=graph_version,
            )
        except Exception:
            logger.warning(
                "[SCHEMA IMPACT] Failed to invalidate graph cache run_id=%s",
                run_id,
                exc_info=True,
            )

    if invalidated_example_ids:
        import asyncio
        from services.vector_db import delete_context_rule, delete_training_example

        cleanup_errors: List[str] = []
        for example_id in invalidated_example_ids:
            for delete_call, args in (
                (delete_training_example, (example_id,)),
                (delete_context_rule, (company_code, f"cr-{example_id}")),
            ):
                try:
                    await asyncio.to_thread(delete_call, *args)
                except Exception as exc:
                    cleanup_errors.append(f"example {example_id}: {exc}")
        try:
            from services.query_memory_cache import invalidate_for_connection

            await invalidate_for_connection(company_code, connection_id)
        except Exception as exc:
            cleanup_errors.append(f"example cache: {exc}")
        if cleanup_errors:
            raise RuntimeError(
                "Schema-impact example cleanup failed: " + "; ".join(cleanup_errors)
            )

    from knowledge_base.storage.qdrant_kb_store import (
        delete_kb_values_by_column,
        delete_kb_values_by_table,
    )

    value_deleted = await delete_kb_values_by_table(
        company_code,
        str(connection_id),
        sorted(plan.deleted_tables),
        raise_on_error=True,
    )
    columns_to_delete: Dict[str, set[str]] = {}
    for mapping in (plan.modified_columns, plan.deleted_columns):
        for table, columns in mapping.items():
            columns_to_delete.setdefault(table, set()).update(columns)
    for table, columns in columns_to_delete.items():
        value_deleted += await delete_kb_values_by_column(
            company_code,
            str(connection_id),
            table,
            sorted(columns),
            raise_on_error=True,
        )

    logger.info(
        "[SCHEMA IMPACT] run=%s stale=%d vector_deletes=%d examples=%d value_vectors=%d",
        run_id,
        len(stale_rows),
        vector_count,
        len(invalidated_example_ids),
        value_deleted,
    )
    return {
        "stale_records": len(stale_rows),
        "vector_deletes_queued": vector_count,
        "examples_invalidated": len(invalidated_example_ids),
        "evaluations_queued": 1,
        "value_vectors_deleted": value_deleted,
    }


async def execute_no_op_run(
    db: Any,
    run_id: str,
    company_code: str,
    connection_id: int,
    plan: RunPlan,
) -> dict[str, Any]:
    """Execute a no-op run: record audit log and transition to completed instantly without calling agents or queueing outbox items."""
    import json
    from sqlalchemy import select, update
    from models import KBPipelineRun, KBPipelineArtifact
    from knowledge_base.governance.constants import WorkflowState
    from knowledge_base.governance import run_service
    from knowledge_base.governance.utils import utcnow

    stmt_run = select(KBPipelineRun).where(
        KBPipelineRun.company_code == company_code,
        KBPipelineRun.connection_id == connection_id,
        KBPipelineRun.run_id == run_id,
    )
    res_run = await db.execute(stmt_run)
    run = res_run.scalar_one_or_none()

    stmt_art = select(KBPipelineArtifact).where(
        KBPipelineArtifact.company_code == company_code,
        KBPipelineArtifact.connection_id == connection_id,
    ).order_by(KBPipelineArtifact.id.desc()).limit(1)
    res_art = await db.execute(stmt_art)
    art = res_art.scalar_one_or_none()

    prior_graph_version = art.graph_version if art else None

    if run and run.workflow_state == WorkflowState.CANCEL_REQUESTED.value:
        return {
            "status": "cancelled",
            "mode": "no_op",
            "run_id": run_id,
            "graph_version": prior_graph_version,
        }

    plan_json = (
        plan.model_dump_json() if hasattr(plan, "model_dump_json") else json.dumps(plan.dict())
    )
    # CAS: refuse to complete over cancel_requested / other terminals
    cas = await db.execute(
        update(KBPipelineRun)
        .where(
            KBPipelineRun.run_id == run_id,
            KBPipelineRun.company_code == company_code,
            KBPipelineRun.connection_id == connection_id,
            KBPipelineRun.workflow_state == WorkflowState.SEGMENT_A_EXECUTING.value,
        )
        .values(
            workflow_state=WorkflowState.COMPLETED.value,
            completed_at=utcnow(),
            graph_version=prior_graph_version,
            plan_json=plan_json,
            updated_at=utcnow(),
        )
    )
    if cas.rowcount != 1:
        await db.rollback()
        if await run_service.check_cancellation_requested(
            db,
            run_id=run_id,
            company_code=company_code,
            connection_id=connection_id,
        ):
            return {
                "status": "cancelled",
                "mode": "no_op",
                "run_id": run_id,
                "graph_version": prior_graph_version,
            }
        return {
            "status": "stale",
            "mode": "no_op",
            "run_id": run_id,
            "graph_version": prior_graph_version,
        }

    from models import KBVectorIndexRun
    stmt_vrun = select(KBVectorIndexRun).where(
        KBVectorIndexRun.company_code == company_code,
        KBVectorIndexRun.connection_id == connection_id,
        KBVectorIndexRun.run_id == run_id,
    )
    res_vrun = await db.execute(stmt_vrun)
    v_run = res_vrun.scalar_one_or_none()
    if not v_run:
        v_run = KBVectorIndexRun(
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            status="completed",
            phase="vector_completed",
            total_items=0,
            completed_items=0,
            failed_items=0,
            batches_total=0,
            batches_completed=0,
        )
        db.add(v_run)
    else:
        v_run.status = "completed"
        v_run.phase = "vector_completed"

    await db.commit()
    logger.info("[INCREMENTAL] Executed no_op run for run_id=%s (0 LLM calls, 0 outbox items)", run_id)

    try:
        from knowledge_base.kb_logger import get_existing_kb_run_log, get_kb_run_log
        rl = get_existing_kb_run_log(run_id) or get_kb_run_log(
            run_id=run_id, company_code=company_code, connection_id=connection_id
        )
        rl.ok("Schema and documents unchanged — pipeline skipped (no-op, 0 LLM calls, 0 vector outbox items).")
        rl.section("PIPELINE COMPLETED")
        rl.stat("Status", "completed (mode=no_op)")
    except Exception as _log_err:
        logger.debug("[KBRunLog] execute_no_op_run log error: %s", _log_err)

    return {
        "status": "completed",
        "mode": "no_op",
        "run_id": run_id,
        "graph_version": prior_graph_version,
    }


async def refresh_kb_values(
    db: Any,
    *,
    company_code: str,
    connection_id: int,
    columns: List[Dict[str, Any]],
    replace_tables: List[str],
    source_version: str,
    langchain_db: Any,
) -> Dict[str, Any]:
    """Sample → fingerprint skip or delete-tables → store → persist meta. Shared by value_update paths."""
    from knowledge_base.agents.agent_value_sampler import sample_and_store_values
    from knowledge_base.agents.value_fingerprint import VALUE_SAMPLING_META_KEY
    from knowledge_base.orchestrator.snapshot_helpers import (
        _load_record_counts,
        _write_value_sampling_meta,
    )

    prev_meta = (await _load_record_counts(company_code, connection_id, db)).get(
        VALUE_SAMPLING_META_KEY
    ) or {}
    prev_fp = prev_meta.get("fingerprint")
    prev_tables = list((prev_meta.get("tables") or {}).keys())
    logger.info(
        "[VALUE_UPDATE][refresh] ENTER company=%s connection_id=%s source_version=%s "
        "columns=%d replace_tables(%d)=%s prev_fingerprint=%s prev_table_fps=%d prev_tables=%s "
        "prev_count=%s prev_sampled_at=%s prev_source_version=%s",
        company_code, connection_id, source_version,
        len(columns), len(replace_tables), replace_tables,
        (prev_fp[:16] + "…") if prev_fp else None,
        len(prev_meta.get("tables") or {}),
        prev_tables,
        prev_meta.get("count"),
        prev_meta.get("sampled_at"),
        prev_meta.get("source_version"),
    )
    result = await sample_and_store_values(
        langchain_db,
        columns,
        str(company_code),
        str(connection_id),
        replace_connection=False,
        replace_tables=replace_tables,
        previous_fingerprint=prev_fp,
        previous_table_fingerprints=prev_meta.get("tables"),
        source_version=source_version,
    )
    new_fp = result.get("fingerprint")
    logger.info(
        "[VALUE_UPDATE][refresh] SAMPLE_DONE skipped=%s reason=%s "
        "fingerprint=%s→%s replaced_tables=%s stored=%s/%s truncated=%s",
        result.get("skipped"), result.get("reason"),
        (prev_fp[:16] + "…") if prev_fp else None,
        (new_fp[:16] + "…") if isinstance(new_fp, str) and new_fp else new_fp,
        result.get("replaced_tables"),
        result.get("stored"), result.get("total"),
        result.get("truncated"),
    )
    if not result.get("skipped"):
        meta = {
            "fingerprint": result.get("fingerprint"),
            "count": result.get("count") or result.get("total") or 0,
            "sampled_at": result.get("sampled_at"),
            "source_version": source_version,
            "tables": result.get("table_fingerprints") or {},
        }
        logger.info(
            "[VALUE_UPDATE][refresh] persisting sampling meta count=%s sampled_at=%s "
            "source_version=%s tables=%s",
            meta["count"], meta["sampled_at"], meta["source_version"],
            list(meta["tables"].keys()),
        )
        await _write_value_sampling_meta(company_code, connection_id, meta, db)
    else:
        logger.info(
            "[VALUE_UPDATE][refresh] meta NOT written (skipped=%s reason=%s)",
            result.get("skipped"), result.get("reason"),
        )
    return result


async def execute_value_update_run(
    db: Any,
    run_id: str,
    company_code: str,
    connection_id: int,
    plan: RunPlan,
    user_id: int = 0,
) -> dict[str, Any]:
    """Data-only refresh: re-sample kb_values, replace stale tables, complete run."""
    import json
    from sqlalchemy import select, update
    from models import KBPipelineRun, KBPipelineArtifact, Connection, User
    from knowledge_base.governance.constants import WorkflowState
    from knowledge_base.governance import run_service
    from knowledge_base.governance.utils import utcnow

    affected = list(getattr(plan, "affected_tables", None) or [])
    if not affected and getattr(plan, "snapshot", None):
        affected = sorted(_extract_table_columns_map(plan.snapshot).keys())

    logger.info(
        "[VALUE_UPDATE][execute] ENTER run_id=%s company=%s connection_id=%s "
        "user_id=%s affected_tables(%d)=%s",
        run_id, company_code, connection_id, user_id, len(affected), affected,
    )

    if await run_service.check_cancellation_requested(
        db,
        run_id=run_id,
        company_code=company_code,
        connection_id=connection_id,
    ):
        return {
            "status": "cancelled",
            "mode": "value_update",
            "run_id": run_id,
            "graph_version": None,
        }

    sampling_result: dict[str, Any] = {"skipped": True, "reason": "not_run"}

    if not affected:
        sampling_result = {"skipped": True, "reason": "no_tables"}
        logger.warning("[VALUE_UPDATE][execute] ABORT reason=no_tables (empty affected_tables)")
    else:
        try:
            from knowledge_base.agents.agent1_tables import parse_tables_from_ddl
            from knowledge_base.agents.agent2_columns import agent2a_column_profiler
            from knowledge_base.governance.schema_catalog import SchemaCatalog
            from services.agent_connection_utils import ensure_connection_pool_and_langchain_db

            catalog = SchemaCatalog.from_snapshot(plan.snapshot or {})
            ddl = catalog.render_ddl_for_agents()
            parsed = parse_tables_from_ddl(ddl) if ddl else []
            scoped = [t for t in parsed if t.get("table_name") in set(affected)]
            columns = agent2a_column_profiler({"tables": scoped}).get("columns", [])
            logger.info(
                "[VALUE_UPDATE][execute] DDL parsed tables=%d scoped=%d columns=%d ddl_len=%d",
                len(parsed), len(scoped), len(columns), len(ddl or ""),
            )

            conn = (
                await db.execute(select(Connection).where(Connection.id == int(connection_id)))
            ).scalar_one_or_none()
            user = None
            if user_id:
                user = (
                    await db.execute(select(User).where(User.id == int(user_id)))
                ).scalar_one_or_none()

            langchain_db, pool_error = (
                await ensure_connection_pool_and_langchain_db(conn, db=db, user=user)
                if conn is not None else (None, "connection_missing")
            )
            if langchain_db is None:
                sampling_result = {"skipped": True, "reason": f"connection_pool_failed: {pool_error}"}
                logger.error(
                    "[VALUE_UPDATE][execute] ABORT connection_pool_failed pool_error=%s "
                    "connection_row=%s",
                    pool_error, conn is not None,
                )
            else:
                logger.info("[VALUE_UPDATE][execute] connection pool OK — calling refresh_kb_values")
                sampling_result = await refresh_kb_values(
                    db,
                    company_code=company_code,
                    connection_id=connection_id,
                    columns=columns,
                    replace_tables=affected,
                    source_version=run_id,
                    langchain_db=langchain_db,
                )
        except Exception as exc:
            logger.exception("[VALUE_UPDATE][execute] sampling failed run_id=%s", run_id)
            sampling_result = {"skipped": True, "reason": str(exc)}

    stmt_art = select(KBPipelineArtifact).where(
        KBPipelineArtifact.company_code == company_code,
        KBPipelineArtifact.connection_id == connection_id,
    ).order_by(KBPipelineArtifact.id.desc()).limit(1)
    art = (await db.execute(stmt_art)).scalar_one_or_none()
    prior_graph_version = art.graph_version if art else None

    if await run_service.check_cancellation_requested(
        db,
        run_id=run_id,
        company_code=company_code,
        connection_id=connection_id,
    ):
        await db.rollback()
        return {
            "status": "cancelled",
            "mode": "value_update",
            "run_id": run_id,
            "graph_version": prior_graph_version,
            "value_sampling": sampling_result,
        }

    skip_reason = str(sampling_result.get("reason") or "")
    sampling_failed = bool(sampling_result.get("failed")) or (
        bool(sampling_result.get("skipped"))
        and skip_reason not in {"fingerprint_unchanged"}
    )

    plan_json = (
        plan.model_dump_json() if hasattr(plan, "model_dump_json") else json.dumps(plan.dict())
    )
    now = utcnow()
    if sampling_failed:
        cas_ok = await run_service.mark_failed(
            db,
            run_id=run_id,
            company_code=company_code,
            connection_id=connection_id,
            error_class="ValueSamplingFailed",
            error_message=skip_reason or "Value sampling failed",
            failed_state=WorkflowState.SEGMENT_A_EXECUTING.value,
        )
        if not cas_ok:
            await db.rollback()
            if await run_service.check_cancellation_requested(
                db,
                run_id=run_id,
                company_code=company_code,
                connection_id=connection_id,
            ):
                return {
                    "status": "cancelled",
                    "mode": "value_update",
                    "run_id": run_id,
                    "graph_version": prior_graph_version,
                    "value_sampling": sampling_result,
                }
            return {
                "status": "stale",
                "mode": "value_update",
                "run_id": run_id,
                "graph_version": prior_graph_version,
                "value_sampling": sampling_result,
            }
        # Keep plan/graph on failure via a scoped update that won't clobber cancel.
        await db.execute(
            update(KBPipelineRun)
            .where(
                KBPipelineRun.run_id == run_id,
                KBPipelineRun.company_code == company_code,
                KBPipelineRun.connection_id == connection_id,
                KBPipelineRun.workflow_state == WorkflowState.FAILED.value,
            )
            .values(
                graph_version=prior_graph_version,
                plan_json=plan_json,
                updated_at=now,
            )
        )
    else:
        cas = await db.execute(
            update(KBPipelineRun)
            .where(
                KBPipelineRun.run_id == run_id,
                KBPipelineRun.company_code == company_code,
                KBPipelineRun.connection_id == connection_id,
                KBPipelineRun.workflow_state == WorkflowState.SEGMENT_A_EXECUTING.value,
            )
            .values(
                workflow_state=WorkflowState.COMPLETED.value,
                completed_at=now,
                graph_version=prior_graph_version,
                plan_json=plan_json,
                updated_at=now,
            )
        )
        if cas.rowcount != 1:
            await db.rollback()
            if await run_service.check_cancellation_requested(
                db,
                run_id=run_id,
                company_code=company_code,
                connection_id=connection_id,
            ):
                return {
                    "status": "cancelled",
                    "mode": "value_update",
                    "run_id": run_id,
                    "graph_version": prior_graph_version,
                    "value_sampling": sampling_result,
                }
            return {
                "status": "stale",
                "mode": "value_update",
                "run_id": run_id,
                "graph_version": prior_graph_version,
                "value_sampling": sampling_result,
            }
        if art:
            art.pipeline_status = "success"
            # This artifact is the published graph projection.  A value-only
            # refresh has not built a new graph, so keep its source run ID for
            # retrieval/status provenance instead of relabelling it as this run.

    await db.commit()
    logger.info(
        "[VALUE_UPDATE][execute] EXIT run_id=%s mode=value_update "
        "skipped=%s reason=%s replaced_tables=%s stored=%s fingerprint=%s",
        run_id,
        sampling_result.get("skipped"),
        sampling_result.get("reason"),
        sampling_result.get("replaced_tables"),
        sampling_result.get("stored"),
        (str(sampling_result.get("fingerprint") or "")[:16] + "…")
        if sampling_result.get("fingerprint") else None,
    )
    return {
        "status": "failed" if sampling_failed else (
            "completed_with_warnings" if sampling_result.get("partial") else "completed"
        ),
        "mode": "value_update",
        "run_id": run_id,
        "graph_version": prior_graph_version,
        "value_sampling": sampling_result,
    }
