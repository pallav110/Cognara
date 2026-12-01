"""
run_smart_pipeline — Incremental KB Pipeline Entry Point

Drop-in replacement for run_pipeline(). Detects what changed since the last run
and routes to the appropriate pipeline:
  - fresh      : Qdrant empty → delegates to existing run_pipeline() unchanged
  - ddl_update : Schema changed → build_incremental_pipeline()
  - doc_update : New SOP, schema unchanged → build_doc_update_pipeline()
  - no-op      : Nothing changed → returns {} immediately

Priority: fresh > ddl_update > doc_update > no-op.
If both DDL and SOP changed, ddl_update runs and the new SOP is bundled into it.

All detection steps are logged to KB_run_logs.txt for debugging and auditing.
"""
from __future__ import annotations

import hashlib
import logging
from typing import Any, Dict, List, Optional, Tuple

from knowledge_base.orchestrator.snapshot_helpers import (
    _load_snapshot,
    _fetch_stored_doc_hashes,
    _load_record_counts,
)
from knowledge_base.kb_logger import get_kb_run_logger, close_kb_run_logger

logger = logging.getLogger(__name__)


async def _smart_value_update(
    *,
    ddl: str,
    company_code: str,
    connection_id: int,
    db,
    user=None,
    connection=None,
    kb_log=None,
    source_version: str = "smart_value_update",
) -> Dict[str, Any]:
    """Re-sample kb_values when schema/docs are unchanged (EV-RET-10)."""
    from config.settings import ENABLE_VALUE_GROUNDING
    logger.info(
        "[VALUE_UPDATE][smart] ENTER company=%s connection_id=%s "
        "ENABLE_VALUE_GROUNDING=%s ddl_len=%d source_version=%s",
        company_code, connection_id, ENABLE_VALUE_GROUNDING, len(ddl or ""), source_version,
    )
    if not ENABLE_VALUE_GROUNDING:
        logger.warning("[VALUE_UPDATE][smart] ABORT feature_disabled")
        return {"pipeline_mode": "no-op", "value_sampling_result": {"skipped": True, "reason": "feature_disabled"}}

    from knowledge_base.agents.agent1_tables import parse_tables_from_ddl
    from knowledge_base.agents.agent2_columns import agent2a_column_profiler
    from knowledge_base.orchestrator.incremental_pipeline import refresh_kb_values
    from services.agent_connection_utils import ensure_connection_pool_and_langchain_db
    from core.maven_db_guard import MavenDBAccessRestrictedError, MAVEN_DB_OFF_HOURS_ERROR_CODE

    parsed = parse_tables_from_ddl(ddl) if ddl else []
    columns = agent2a_column_profiler({"tables": parsed}).get("columns", [])
    affected = sorted({c.get("table") for c in columns if c.get("table")})
    logger.info(
        "[VALUE_UPDATE][smart] parsed_tables=%d columns=%d affected_tables(%d)=%s",
        len(parsed), len(columns), len(affected), affected,
    )

    langchain_db = None
    pool_error = "connection_missing"
    if connection is not None:
        try:
            langchain_db, pool_error = await ensure_connection_pool_and_langchain_db(
                connection, db=db, user=user,
            )
        except MavenDBAccessRestrictedError:
            if kb_log:
                kb_log.info("VALUE_UPDATE skipped: restricted")
            return {
                "pipeline_mode": "value_update",
                "value_sampling_result": {
                    "skipped": True,
                    "reason": "restricted",
                    "error_code": MAVEN_DB_OFF_HOURS_ERROR_CODE,
                },
            }
    if langchain_db is None:
        msg = f"connection_pool_failed: {pool_error}"
        logger.error("[VALUE_UPDATE][smart] ABORT %s", msg)
        if kb_log:
            kb_log.info("VALUE_UPDATE skipped: %s", msg)
        return {"pipeline_mode": "value_update", "value_sampling_result": {"skipped": True, "reason": msg}}

    result = await refresh_kb_values(
        db,
        company_code=company_code,
        connection_id=connection_id,
        columns=columns,
        replace_tables=affected,
        source_version=source_version,
        langchain_db=langchain_db,
    )
    logger.info(
        "[VALUE_UPDATE][smart] DONE skipped=%s reason=%s replaced_tables=%s stored=%s",
        result.get("skipped"), result.get("reason"),
        result.get("replaced_tables"), result.get("stored"),
    )
    if kb_log:
        kb_log.info("VALUE_UPDATE done: %s", result.get("reason") or result.get("replaced_tables"))
    return {"pipeline_mode": "value_update", "value_sampling_result": result}


# ---------------------------------------------------------------------------
# Detection helpers
# ---------------------------------------------------------------------------

async def _is_fresh_run(company_code: str, connection_id: int) -> bool:
    """Return True if the Qdrant collection is missing or empty for this company+connection."""
    from knowledge_base.storage.qdrant_kb_store import (
        get_kb_collection_name,
        get_qdrant_client_async,
        get_kb_collection_stats,
    )
    try:
        client = await get_qdrant_client_async()
        collection_name = get_kb_collection_name(company_code, connection_id)
        exists = await client.collection_exists(collection_name)
        if not exists:
            return True
        stats = await get_kb_collection_stats(company_code, connection_id)
        points = stats.get("points_count") or 0
        return points == 0
    except Exception as exc:
        logger.warning("_is_fresh_run check failed (%s) — treating as fresh", exc)
        return True


async def _diff_schema(
    ddl: str,
    company_code: str,
    connection_id: int,
    db,
    kb_log=None,
) -> Tuple[List[str], List[str], Dict[str, List[str]], Dict[str, List[str]], Dict[str, Any], List[Dict]]:
    """Parse incoming DDL and diff against stored snapshot.

    Returns:
        new_table_names, deleted_table_names, new_columns, deleted_columns,
        snapshot (raw dict from DB), parsed_tables (full list from parse_tables_from_ddl)
    """
    from knowledge_base.agents.agent1_tables import parse_tables_from_ddl
    import json

    parsed_tables = parse_tables_from_ddl(ddl)

    snapshot = await _load_snapshot(company_code, connection_id, db)

    # Debug: Print snapshot details
    print(f"\n[_diff_schema DEBUG] Snapshot loaded:")
    print(f"  Type: {type(snapshot)}")
    print(f"  Length: {len(snapshot)}")
    print(f"  Content: {json.dumps(snapshot, indent=2)}")
    if kb_log:
        kb_log.info(f"[_diff_schema DEBUG] Snapshot loaded:")
        kb_log.info(f"  Type: {type(snapshot)}")
        kb_log.info(f"  Length: {len(snapshot)}")
        kb_log.info(f"  Content: {json.dumps(snapshot, indent=2)}")

    if not snapshot:
        # No snapshot — Qdrant has data but state row missing (partial state).
        # Treat all current tables as "new" so agents re-run and snapshot gets written.
        msg = (
            f"_diff_schema: no snapshot found for company={company_code} "
            f"connection_id={connection_id} — treating all {len(parsed_tables)} tables as new. "
            "Check server logs for _load_state_row warnings if this is unexpected."
        )
        logger.warning(msg)
        if kb_log:
            kb_log.warning(msg)
        return (
            [t["table_name"] for t in parsed_tables],
            [], {}, {}, snapshot, parsed_tables,
        )

    current_tables = {t["table_name"] for t in parsed_tables}
    stored_tables  = set(snapshot.keys())

    new_table_names     = sorted(current_tables - stored_tables)
    deleted_table_names = sorted(stored_tables - current_tables)

    new_columns:     Dict[str, List[str]] = {}
    deleted_columns: Dict[str, List[str]] = {}

    for table in parsed_tables:
        name = table["table_name"]
        if name not in snapshot:
            continue  # already in new_table_names

        raw_stored = snapshot[name].get("columns", [])
        # Backward compat: old snapshots store a list of names; new ones store {name: type}
        if isinstance(raw_stored, dict):
            stored_col_types = raw_stored
        else:
            stored_col_types = {col: "" for col in raw_stored}

        current_col_types = {c["name"]: c.get("type", "") for c in table.get("columns", [])}
        current_cols = set(current_col_types.keys())
        stored_cols  = set(stored_col_types.keys())

        added   = sorted(current_cols - stored_cols)
        removed = sorted(stored_cols - current_cols)
        if added:
            new_columns[name] = added
        if removed:
            deleted_columns[name] = removed

        # Detect type changes for columns present in both snapshots.
        # Guard stored_type != "" skips old-format rows where type was never recorded,
        # avoiding a false-positive flood on the first run after the snapshot upgrade.
        for col_name in current_cols & stored_cols:
            current_type = current_col_types[col_name].lower().strip()
            stored_type  = stored_col_types[col_name].lower().strip()
            if stored_type and current_type != stored_type:
                # Treat as delete + re-add so the incremental pipeline removes stale
                # relationship KB records and rebuilds them with correct type checking.
                deleted_columns.setdefault(name, [])
                if col_name not in deleted_columns[name]:
                    deleted_columns[name].append(col_name)
                new_columns.setdefault(name, [])
                if col_name not in new_columns[name]:
                    new_columns[name].append(col_name)

    return new_table_names, deleted_table_names, new_columns, deleted_columns, snapshot, parsed_tables



async def _diff_docs(
    sop_doc_hashes: Dict[str, str],
    company_code: str,
    connection_id: int,
    db,
) -> Tuple[Dict[str, str], bool]:
    """Compare per-file hashes against stored doc_hashes.

    Returns (new_hashes, any_new): new_hashes = {filename: md5} for files that are
    new or whose content changed since the last run. any_new=False if nothing changed.
    """
    if not sop_doc_hashes:
        return {}, False
    stored = await _fetch_stored_doc_hashes(company_code, connection_id, db)
    new_hashes = {
        fname: h for fname, h in sop_doc_hashes.items()
        if fname not in stored or stored[fname] != h
    }
    return new_hashes, bool(new_hashes)


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

async def run_smart_pipeline(
    ddl: str,
    sop: str = "",
    doc_context=None,
    user=None,
    connection=None,
    connection_id: Optional[int] = None,
    company_code: Optional[str] = None,
    db=None,
    sop_doc_hashes: Optional[Dict[str, str]] = None,
    graph_output_path: Optional[str] = None,
    kb_output_path: Optional[str] = None,
    issues_output_path: Optional[str] = None,
    progress_callback=None,
) -> Dict[str, Any]:
    """
    Smart KB pipeline entry point. Detects what changed and routes accordingly.
    Same signature as run_pipeline() — drop-in replacement.
    
    All detection steps are logged to KB_run_logs.txt.
    """
    
    # Initialize KB logger for this run
    kb_log = get_kb_run_logger(
        company_code=company_code or "unknown",
        run_id=f"conn{connection_id or 0}",
    )
    
    try:
        # Build per-file hash dict.  Caller supplies one when it knows filenames
        # (router path).  Fall back to hashing the whole sop string under the
        # key "sop" so the old single-doc code path still works.
        _sop_doc_hashes: Dict[str, str] = sop_doc_hashes or (
            {"sop": hashlib.md5(sop.encode()).hexdigest()} if sop and sop.strip() else {}
        )

        kb_log.info("=" * 100)
        kb_log.info("SMART PIPELINE ENTRY POINT")
        kb_log.info("=" * 100)
        kb_log.info("INPUT PARAMETERS:")
        kb_log.info("  company_code=%s", company_code)
        kb_log.info("  connection_id=%s", connection_id)
        kb_log.info("  user_id=%s", getattr(user, 'id', None))
        kb_log.info("  connection_id=%s", getattr(connection, 'id', None))
        kb_log.info("  ddl_length=%d chars", len(ddl or ''))
        kb_log.info("  sop_length=%d chars", len(sop or ''))
        kb_log.info("  doc_context_provided=%s", doc_context is not None)
        kb_log.info("=" * 100)

        # ── STEP 1: Fresh check ───────────────────────────────────────────────────
        kb_log.info("")
        kb_log.info("STEP 1: FRESH RUN CHECK")
        kb_log.info("-" * 100)
        
        if not company_code:
            kb_log.warning("STEP 1 RESULT: company_code is None/empty — treating as fresh")
            is_fresh = True
        else:
            kb_log.info(
                "Checking if Qdrant collection is empty for company_code=%s connection_id=%s",
                company_code, connection_id,
            )
            is_fresh = await _is_fresh_run(company_code, connection_id)
        
        kb_log.info("STEP 1 RESULT: is_fresh_run=%s", is_fresh)
        
        if is_fresh:
            kb_log.info("")
            kb_log.info("=" * 100)
            kb_log.info("ROUTING DECISION: FRESH MODE")
            kb_log.info("=" * 100)
            kb_log.info("Qdrant collection is empty or missing.")
            kb_log.info("Delegating to existing run_pipeline() (full 13-agent pipeline).")
            kb_log.info("After success, snapshot will be written to kb_pipeline_state table.")
            kb_log.info("")
            
            logger.info("run_smart_pipeline: fresh run detected — delegating to run_pipeline()")
            from knowledge_base.orchestrator.langgraph_pipeline import run_pipeline
            
            # Load record_counts for fresh run (usually empty, but carry forward if exists)
            record_counts = await _load_record_counts(company_code, connection_id, db) if company_code and connection_id else {}
            
            result = await run_pipeline(
                ddl=ddl, sop=sop, doc_context=doc_context,
                user=user, connection=connection, connection_id=connection_id,
                company_code=company_code, db=db,
                sop_doc_hashes=_sop_doc_hashes,
                graph_output_path=graph_output_path,
                kb_output_path=kb_output_path,
                issues_output_path=issues_output_path,
                progress_callback=progress_callback,
                record_counts=record_counts,
            )
            
            kb_log.info("FRESH RUN COMPLETE:")
            kb_log.info("  knowledgebase_records=%d", len(result.get('knowledgebase', [])))
            kb_log.info("  issueslog_records=%d", len(result.get('issueslog', [])))
            kb_log.info("  halt=%s", result.get('halt', False))
            kb_log.info("  error=%s", result.get('error'))
            kb_log.info("")
            kb_log.info("=" * 100)
            kb_log.info("SMART PIPELINE EXIT: FRESH MODE COMPLETE")
            kb_log.info("=" * 100)
            return result

        # ── STEP 2: Schema diff ───────────────────────────────────────────────────
        kb_log.info("")
        kb_log.info("STEP 2: SCHEMA DIFF")
        kb_log.info("-" * 100)
        kb_log.info("Qdrant collection exists with data. Checking for schema changes...")
        kb_log.info("Parsing incoming DDL and comparing against stored snapshot...")
        
        (new_table_names, deleted_table_names,
         new_columns, deleted_columns,
         snapshot, parsed_tables) = await _diff_schema(ddl, company_code, connection_id, db, kb_log)

        any_ddl_change = bool(
            new_table_names or deleted_table_names or new_columns or deleted_columns
        )
        
        kb_log.info("")
        kb_log.info("STEP 2 RESULTS:")
        kb_log.info("  any_ddl_change=%s", any_ddl_change)
        kb_log.info("  new_table_names=%s (%d)", new_table_names, len(new_table_names))
        kb_log.info("  deleted_table_names=%s (%d)", deleted_table_names, len(deleted_table_names))
        kb_log.info("  new_columns=%s", new_columns)
        kb_log.info("  deleted_columns=%s", deleted_columns)
        kb_log.info("  parsed_tables_count=%d", len(parsed_tables))
        kb_log.info("  stored_snapshot_tables=%d", len(snapshot))

        # ── STEP 3: Doc diff (only when DDL also changed — SOP is bundled into ddl_update) ──
        new_sop        = ""
        new_sop_hashes: Dict[str, str] = {}

        kb_log.info("")
        kb_log.info("STEP 3: SOP DIFF (only if DDL changed)")
        kb_log.info("-" * 100)

        if any_ddl_change and _sop_doc_hashes:
            kb_log.info("DDL changed AND SOP provided. Checking if SOP is new...")
            new_sop_hashes, any_new_doc = await _diff_docs(_sop_doc_hashes, company_code, connection_id, db)

            kb_log.info("STEP 3 RESULTS:")
            kb_log.info("  incoming_files=%s", list(_sop_doc_hashes.keys()))
            kb_log.info("  new_files=%s", list(new_sop_hashes.keys()))
            kb_log.info("  any_new_doc=%s", any_new_doc)

            if any_new_doc:
                new_sop = sop
                kb_log.info(
                    "  ACTION: New/changed SOP file(s) detected — will be bundled into ddl_update run  "
                    "new_sop_len=%d chars (sop arg was %d chars)",
                    len(new_sop), len(sop),
                )
                logger.info("run_smart_pipeline: new SOP bundled into ddl_update run")
            else:
                kb_log.info("  ACTION: All SOP files already seen — will NOT be bundled into ddl_update run")
        else:
            kb_log.info("STEP 3 SKIPPED:")
            kb_log.info("  any_ddl_change=%s", any_ddl_change)
            kb_log.info("  sop_files_provided=%d", len(_sop_doc_hashes))
            kb_log.info("  ACTION: No SOP bundling needed")

        # ── STEP 4a: No DDL change — check for doc_update ────────────────────────
        kb_log.info("")
        kb_log.info("STEP 4: ROUTING DECISION")
        kb_log.info("-" * 100)
        
        if not any_ddl_change:
            kb_log.info("No DDL changes detected. Checking for doc_update mode...")

            if not _sop_doc_hashes:
                from config.settings import ENABLE_VALUE_GROUNDING
                if ENABLE_VALUE_GROUNDING:
                    kb_log.info("")
                    kb_log.info("=" * 100)
                    kb_log.info("ROUTING DECISION: VALUE_UPDATE MODE")
                    kb_log.info("=" * 100)
                    logger.info("run_smart_pipeline: value_update (no DDL/SOP change)")
                    result = await _smart_value_update(
                        ddl=ddl,
                        company_code=company_code,
                        connection_id=connection_id,
                        db=db,
                        user=user,
                        connection=connection,
                        kb_log=kb_log,
                    )
                    kb_log.info("=" * 100)
                    kb_log.info("SMART PIPELINE EXIT: VALUE_UPDATE MODE")
                    kb_log.info("=" * 100)
                    return result

                kb_log.info("")
                kb_log.info("=" * 100)
                kb_log.info("ROUTING DECISION: NO-OP MODE")
                kb_log.info("=" * 100)
                kb_log.info("No DDL change AND no SOP provided.")
                kb_log.info("Nothing to do — returning empty result.")
                kb_log.info("")

                logger.info("run_smart_pipeline: no DDL or doc changes — no-op")
                kb_log.info("=" * 100)
                kb_log.info("SMART PIPELINE EXIT: NO-OP MODE")
                kb_log.info("=" * 100)
                return {}

            new_sop_hashes, any_new_doc = await _diff_docs(_sop_doc_hashes, company_code, connection_id, db)

            kb_log.info("SOP provided but DDL unchanged.")
            kb_log.info("  incoming_files=%s", list(_sop_doc_hashes.keys()))
            kb_log.info("  new_files=%s", list(new_sop_hashes.keys()))
            kb_log.info("  any_new_doc=%s", any_new_doc)

            if not any_new_doc:
                from config.settings import ENABLE_VALUE_GROUNDING
                if ENABLE_VALUE_GROUNDING:
                    kb_log.info("")
                    kb_log.info("=" * 100)
                    kb_log.info("ROUTING DECISION: VALUE_UPDATE MODE")
                    kb_log.info("=" * 100)
                    kb_log.info("SOP already processed; refreshing kb_values only.")
                    logger.info("run_smart_pipeline: value_update (SOP unchanged)")
                    result = await _smart_value_update(
                        ddl=ddl,
                        company_code=company_code,
                        connection_id=connection_id,
                        db=db,
                        user=user,
                        connection=connection,
                        kb_log=kb_log,
                    )
                    kb_log.info("=" * 100)
                    kb_log.info("SMART PIPELINE EXIT: VALUE_UPDATE MODE")
                    kb_log.info("=" * 100)
                    return result

                kb_log.info("")
                kb_log.info("=" * 100)
                kb_log.info("ROUTING DECISION: NO-OP MODE")
                kb_log.info("=" * 100)
                kb_log.info("SOP hash already stored — SOP was already processed.")
                kb_log.info("Nothing to do — returning empty result.")
                kb_log.info("")
                
                logger.info("run_smart_pipeline: SOP already processed — no-op")
                kb_log.info("=" * 100)
                kb_log.info("SMART PIPELINE EXIT: NO-OP MODE")
                kb_log.info("=" * 100)
                return {}

            kb_log.info("")
            kb_log.info("=" * 100)
            kb_log.info("ROUTING DECISION: DOC_UPDATE MODE")
            kb_log.info("=" * 100)
            kb_log.info("New/changed SOP file(s) detected.")
            kb_log.info("Schema unchanged, but SOP has new content.")
            kb_log.info("Running doc_update pipeline (agent3a + agent3d only).")
            kb_log.info("  new_files=%s", list(new_sop_hashes.keys()))
            kb_log.info("  snapshot_tables=%d", len(snapshot))
            kb_log.info("")

            logger.info("run_smart_pipeline: doc_update mode — %d new/changed file(s)", len(new_sop_hashes))

            from knowledge_base.orchestrator.doc_update_pipeline import build_doc_update_pipeline
            from knowledge_base.agents.agent1_tables import parse_tables_from_ddl
            pipeline = build_doc_update_pipeline()

            kb_log.info("doc_update pipeline built. Invoking ainvoke()...")

            # Load record_counts for doc_update
            record_counts = await _load_record_counts(company_code, connection_id, db) if company_code and connection_id else {}

            # Agent12 schema validation needs parsed_tables to build column_id_set.
            # Agents 1/2 don't run in doc_update mode, so we parse DDL here and
            # inject it directly — same source used by _diff_schema in fresh/ddl_update.
            _doc_update_parsed_tables = parse_tables_from_ddl(ddl)
            kb_log.info("doc_update: parsed_tables=%d (for agent12 schema validation)", len(_doc_update_parsed_tables))

            initial_state: Dict[str, Any] = {
                "ddl":                   ddl,
                "sop":                   sop,
                "sop_original":          sop,
                "doc_context":           None,
                "user":                  user,
                "connection":            connection,
                "connection_id":         connection_id,
                "company_code":          company_code,
                "db":                    db,
                "pipeline_mode":         "doc_update",
                "snapshot":              snapshot,
                "parsed_tables":         _doc_update_parsed_tables,
                "new_sop_hashes":        new_sop_hashes,
                "record_counts":         record_counts,
                "affected_tables":       [],
                "needs_graph_rebuild":   False,
                "relationship_annotations": [],
                # Annotated parallel-agent keys must be initialised
                "constraints":    [],
                "metrics":        [],
                "derivedlogic":   [],
                "businessrules":  [],
                "rolemappings":   [],
                "flows":          [],
                "_agent_timings": {},
                "_progress_callback": progress_callback,
                "_kb_output_path":    kb_output_path,
                "_graph_output_path": graph_output_path,
                "_issues_output_path": issues_output_path,
            }
            result = await pipeline.ainvoke(initial_state)

            kb_log.info("")
            kb_log.info("DOC_UPDATE PIPELINE COMPLETE:")
            kb_log.info("  relationship_annotations=%d", len(result.get('relationship_annotations', [])))
            kb_log.info("  knowledgebase_records=%d", len(result.get('knowledgebase', [])))
            kb_log.info("  needs_graph_rebuild=%s", result.get('needs_graph_rebuild'))
            kb_log.info("  new_sop_hashes_stored=%s", list((result.get('new_sop_hashes') or {}).keys()))
            kb_log.info("")
            kb_log.info("=" * 100)
            kb_log.info("SMART PIPELINE EXIT: DOC_UPDATE MODE COMPLETE")
            kb_log.info("=" * 100)
            return result

        # ── STEP 4b: DDL update ───────────────────────────────────────────────────
        affected_tables = sorted(
            set(new_table_names) | set(deleted_table_names)
            | set(new_columns.keys()) | set(deleted_columns.keys())
        )

        kb_log.info("")
        kb_log.info("=" * 100)
        kb_log.info("ROUTING DECISION: DDL_UPDATE MODE")
        kb_log.info("=" * 100)
        kb_log.info("Schema changes detected. Running incremental pipeline.")
        kb_log.info("  new_tables=%d: %s", len(new_table_names), new_table_names)
        kb_log.info("  deleted_tables=%d: %s", len(deleted_table_names), deleted_table_names)
        kb_log.info("  tables_with_new_columns=%d: %s", len(new_columns), list(new_columns.keys()))
        kb_log.info("  tables_with_deleted_columns=%d: %s", len(deleted_columns), list(deleted_columns.keys()))
        kb_log.info("  affected_tables=%d: %s", len(affected_tables), affected_tables)
        kb_log.info("  sop_bundled=%s (%d file(s))", bool(new_sop_hashes), len(new_sop_hashes))
        if new_sop_hashes:
            kb_log.info("  new_sop_files=%s", list(new_sop_hashes.keys()))
        kb_log.info("")

        logger.info(
            "run_smart_pipeline: ddl_update — +%d tables -%d tables, %d col changes, %d affected",
            len(new_table_names), len(deleted_table_names),
            len(new_columns) + len(deleted_columns), len(affected_tables),
        )

        from knowledge_base.orchestrator.incremental_pipeline import build_incremental_pipeline
        pipeline = build_incremental_pipeline()
        
        kb_log.info(
            "ddl_update pipeline built. Invoking ainvoke()...  "
            "initial_state[sop]_len=%d  initial_state[sop_original]_len=%d",
            len(new_sop), len(new_sop),
        )

        # Load record_counts for ddl_update
        record_counts = await _load_record_counts(company_code, connection_id, db) if company_code and connection_id else {}

        initial_state = {
            "ddl":                   ddl,
            "sop":                   new_sop,
            "sop_original":          new_sop,
            "doc_context":           doc_context,
            "user":                  user,
            "connection":            connection,
            "connection_id":         connection_id,
            "company_code":          company_code,
            "db":                    db,
            "pipeline_mode":         "ddl_update",
            "new_table_names":       new_table_names,
            "deleted_table_names":   deleted_table_names,
            "new_columns":           new_columns,
            "deleted_columns":       deleted_columns,
            "affected_tables":       affected_tables,
            "snapshot":              snapshot,
            "parsed_tables":         parsed_tables,
            "new_sop_hashes":        new_sop_hashes,
            "record_counts":         record_counts,
            # Deletion targets — set by ddl_sub_paths_node
            "records_to_delete_by_table":  [],
            "records_to_delete_by_column": [],
            # Annotated parallel-agent keys must be initialised
            "constraints":    [],
            "metrics":        [],
            "derivedlogic":   [],
            "businessrules":  [],
            "rolemappings":   [],
            "flows":          [],
            "_agent_timings": {},
            "_progress_callback": progress_callback,
            "_kb_output_path":    kb_output_path,
            "_graph_output_path": graph_output_path,
            "_issues_output_path": issues_output_path,
        }
        result = await pipeline.ainvoke(initial_state)
        
        kb_log.info("")
        kb_log.info("DDL_UPDATE PIPELINE COMPLETE:")
        kb_log.info("  table_annotations=%d", len(result.get('table_annotations', [])))
        kb_log.info("  column_annotations=%d", len(result.get('column_annotations', [])))
        kb_log.info("  relationship_annotations=%d", len(result.get('relationship_annotations', [])))
        kb_log.info("  records_deleted_by_table=%s", result.get('records_to_delete_by_table', []))
        kb_log.info("  records_deleted_by_column=%s", result.get('records_to_delete_by_column', []))
        kb_log.info("  knowledgebase_records=%d", len(result.get('knowledgebase', [])))
        kb_log.info("  issueslog_records=%d", len(result.get('issueslog', [])))
        kb_log.info("  snapshot_updated=%s", bool(result.get('snapshot')))
        kb_log.info("  new_sop_hashes_stored=%s", list((result.get('new_sop_hashes') or {}).keys()))
        kb_log.info("")
        kb_log.info("=" * 100)
        kb_log.info("SMART PIPELINE EXIT: DDL_UPDATE MODE COMPLETE")
        kb_log.info("=" * 100)
        return result
        
    except Exception as exc:
        kb_log.exception("SMART PIPELINE EXCEPTION: %s", exc)
        logger.exception("run_smart_pipeline failed: %s", exc)
        raise
    finally:
        close_kb_run_logger(kb_log)
