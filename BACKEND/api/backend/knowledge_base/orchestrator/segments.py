"""
Segment Interfaces & Async Execution Wrappers for Knowledge Base Pipeline.

Defines:
- compute_run_plan
- run_segment_a
- run_segment_b
- run_segment_c
"""
from __future__ import annotations

import json
import logging
import time
from collections import defaultdict
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from config.database import db_manager
from knowledge_base.hitl.question_builder import build_join_questions, persist_join_questions
from knowledge_base.hitl.schemas import RunPlan, SegmentResult
from models import (
    Connection,
    ConnectionTablePreference,
    KBHitlQueue,
    KBKnowledgeEntity,
    KBKnowledgeRelationship,
    KBPipelineArtifact,
    KBPipelineRun,
    User,
    utcnow,
)

logger = logging.getLogger(__name__)

from knowledge_base.kb_logger import get_kb_run_log, get_existing_kb_run_log, close_kb_run_log, log_field_samples


# =============================================================================
# Helper Functions
# =============================================================================

async def _emit_progress_event(progress_callback: Any, event: Dict[str, Any]) -> bool:
    """Deliver a segment-level event to a sync or async progress callback."""
    if not progress_callback or not callable(progress_callback):
        return False
    import inspect

    try:
        result = progress_callback(event)
        if inspect.isawaitable(result):
            await result
        return True
    except Exception as cb_err:
        logger.warning("Failed to emit progress event %s: %s", event.get("event"), cb_err)
        return False


async def _get_or_create_pipeline_artifact(
    db: Any,
    *,
    company_code: str,
    connection_id: int,
) -> KBPipelineArtifact:
    """Load the connection artifact or create it safely under concurrent runs."""
    stmt = select(KBPipelineArtifact).where(
        KBPipelineArtifact.company_code == company_code,
        KBPipelineArtifact.connection_id == connection_id,
    )
    artifact = (await db.execute(stmt)).scalar_one_or_none()
    if artifact is not None:
        return artifact

    artifact = KBPipelineArtifact(
        company_code=company_code,
        connection_id=connection_id,
    )
    try:
        async with db.begin_nested():
            db.add(artifact)
            await db.flush()
        return artifact
    except IntegrityError:
        artifact = (await db.execute(stmt)).scalar_one_or_none()
        if artifact is None:
            raise
        return artifact


async def _resolve_ddl_and_sop(
    db: Any,
    company_code: str,
    connection_id: int,
    user_id: int,
    plan: Optional[RunPlan],
    ddl_input: str = "",
    sop_input: str = "",
) -> Tuple[str, str]:
    """Resolve or reconstruct DDL and SOP content for pipeline execution."""
    ddl = ddl_input.strip() if ddl_input else ""
    sop = sop_input.strip() if sop_input else ""

    if not sop and plan:
        sop = (getattr(plan, "sop_text", None) or (plan.get("sop_text") if isinstance(plan, dict) else "") or "").strip()

    if not ddl and connection_id:
        filters = [
            ConnectionTablePreference.connection_id == connection_id,
            ConnectionTablePreference.is_available == 1,
        ]
        if user_id:
            filters.append(ConnectionTablePreference.user_id == user_id)
        if company_code:
            filters.append(ConnectionTablePreference.company_code == company_code)

        stmt = select(ConnectionTablePreference).where(*filters)
        res = await db.execute(stmt)
        prefs = res.scalars().all()
        if prefs:
            ddl_parts = []
            for pref in prefs:
                cols_dict: Dict[str, str] = {}
                if pref.columns_json:
                    try:
                        cols_data = json.loads(pref.columns_json)
                        if isinstance(cols_data, list):
                            cols_dict = {
                                str(c.get("name") or c.get("column") or ""): str(c.get("type") or c.get("datatype") or "TEXT")
                                for c in cols_data if isinstance(c, dict)
                            }
                        elif isinstance(cols_data, dict):
                            cols_dict = {str(k): str(v) for k, v in cols_data.items()}
                    except Exception:
                        pass
                col_lines = [f"  `{col}` {dtype or 'TEXT'}" for col, dtype in cols_dict.items() if col]
                if not col_lines:
                    col_lines = ["  `id` INT"]
                ddl_parts.append(f"CREATE TABLE `{pref.table_name}` (\n" + ",\n".join(col_lines) + "\n);")
            ddl = "\n\n".join(ddl_parts)

    if not ddl and plan and plan.snapshot:
        ddl_parts = []
        for tbl, info in plan.snapshot.items():
            cols = info.get("columns", {}) if isinstance(info, dict) else {}
            if isinstance(cols, dict):
                col_lines = [f"  `{col}` {dtype or 'TEXT'}" for col, dtype in cols.items()]
            elif isinstance(cols, list):
                col_lines = [f"  `{col}` TEXT" for col in cols]
            else:
                col_lines = ["  `id` INT"]
            if not col_lines:
                col_lines = ["  `id` INT"]
            ddl_parts.append(f"CREATE TABLE `{tbl}` (\n" + ",\n".join(col_lines) + "\n);")
        ddl = "\n\n".join(ddl_parts)

    return ddl, sop


def _unwrap_snapshot_tables(snapshot: Any) -> Tuple[List[str], List[str]]:
    """Return (wrapper_keys, real_table_names) from a schema snapshot dict."""
    if not isinstance(snapshot, dict):
        return [], []
    wrapper_keys = sorted(str(k) for k in snapshot.keys())
    tables_data = snapshot.get("tables", snapshot)
    if isinstance(tables_data, dict):
        names = [str(k) for k in tables_data.keys() if str(k).lower() not in {"dialect", "tables"}]
        return wrapper_keys, sorted(names)
    if isinstance(tables_data, list):
        names = []
        for item in tables_data:
            if isinstance(item, str):
                names.append(item)
            elif isinstance(item, dict):
                name = item.get("table_name") or item.get("name")
                if name:
                    names.append(str(name))
        return wrapper_keys, sorted(names)
    return wrapper_keys, []


# =============================================================================
# Orchestrator Async Function Signatures & Implementations
# =============================================================================

async def compute_run_plan(run_id: str, company_code: str, connection_id: int) -> RunPlan:
    """
    Diffs incoming database DDL and SOP documents against KBPipelineState.
    Returns the delta RunPlan determining execution mode ('fresh', 'ddl_update', etc.).
    """
    from knowledge_base.orchestrator.incremental_pipeline import compute_run_plan as _compute_plan
    async with db_manager.SessionLocal() as db:
        plan = await _compute_plan(db, company_code=company_code, connection_id=connection_id, run_id=run_id)

    # ── Narrative log: pipeline START ─────────────────────────────────────────
    try:
        rl = get_kb_run_log(run_id=run_id, company_code=company_code, connection_id=connection_id)
        rl.section("PIPELINE STARTED")

        mode = getattr(plan, "mode", "unknown")
        is_fresh = mode == "fresh"
        snapshot_raw = {}
        if hasattr(plan, "snapshot") and plan.snapshot:
            snapshot_raw = plan.snapshot if isinstance(plan.snapshot, dict) else {}
        wrapper_keys, snapshot_table_names = _unwrap_snapshot_tables(snapshot_raw)
        n_tables = len(snapshot_table_names)

        rl.stat("Run ID", run_id)
        rl.stat("Company Code", company_code)
        rl.stat("Connection ID", connection_id)
        rl.stat("Mode", mode)
        rl.stat("Run type", "FRESH RUN (no prior KB state)" if is_fresh else f"RETRY / UPDATE (mode={mode})")
        rl.stat("Schema snapshot wrapper keys", ", ".join(wrapper_keys) or "(none)")
        rl.stat("Tables in schema snapshot", n_tables)

        if hasattr(plan, "db_type") and plan.db_type:
            rl.stat("DB dialect", plan.db_type)
        if hasattr(plan, "new_doc_hashes") and plan.new_doc_hashes:
            rl.stat("New/changed documents", len(plan.new_doc_hashes))

        if n_tables > 0:
            rl.record_list("Tables detected in snapshot", snapshot_table_names, max_shown=30)

        if mode in ("no_op", "no-op"):
            rl.ok("Schema and documents unchanged — pipeline will be skipped (no-op)")
        elif mode == "value_update":
            rl.ok(
                "Schema/docs unchanged but value grounding ON — "
                "will refresh kb_values (value_update)"
            )
            if getattr(plan, "affected_tables", None):
                rl.stat("affected_tables for value refresh", len(plan.affected_tables))
                rl.record_list("Tables to re-sample", sorted(plan.affected_tables), max_shown=30)
    except Exception as _log_err:
        logger.debug("[KBRunLog] compute_run_plan log error: %s", _log_err)

    return plan


async def run_segment_a(
    run_id: str,
    company_code: str,
    connection_id: int,
    user_id: int,
    plan: RunPlan,
    ddl: str = "",
    sop: str = "",
    doc_context: Any = None,
    progress_callback: Any = None,
    **kwargs: Any,
) -> SegmentResult:
    """
    Segment A: Schema Profiler & Join Graph Construction.
    Orchestrates Agents 0-3 + Categorical Profiler, stages proposed entities & relationships,
    populates Gate 1 (kb_hitl_queue), updates kb_pipeline_artifacts, and pauses.
    """
    if plan and plan.mode in ("no_op", "no-op"):
        logger.info("[SEGMENT A] no_op mode detected — skipping Segment A execution for run_id=%s", run_id)
        async with db_manager.SessionLocal() as db:
            from knowledge_base.orchestrator.incremental_pipeline import execute_no_op_run
            await execute_no_op_run(db, run_id, company_code, connection_id, plan)
        return SegmentResult(
            status="completed",
            next_gate=None,
            gate_has_items=False,
            error=None,
        )

    if plan and plan.mode == "value_update":
        logger.info(
            "[VALUE_UPDATE][segment_a] short-circuit value_update run_id=%s "
            "company=%s connection_id=%s affected_tables=%s",
            run_id, company_code, connection_id,
            getattr(plan, "affected_tables", None),
        )
        async with db_manager.SessionLocal() as db:
            from knowledge_base.orchestrator.incremental_pipeline import execute_value_update_run
            await execute_value_update_run(
                db, run_id, company_code, connection_id, plan, user_id=user_id,
            )
        return SegmentResult(
            status="completed",
            next_gate=None,
            gate_has_items=False,
            error=None,
        )

    from knowledge_base.orchestrator.langgraph_pipeline import build_segment_a_pipeline

    logger.info("[SEGMENT A] Starting Segment A execution run_id=%s company=%s connection_id=%s",
                run_id, company_code, connection_id)

    # ── Narrative log: Segment A START ───────────────────────────────────────
    try:
        rl_a = get_existing_kb_run_log(run_id) or get_kb_run_log(
            run_id=run_id, company_code=company_code, connection_id=connection_id
        )
        rl_a.section("SEGMENT A — SCHEMA PROFILING & JOIN GRAPH CONSTRUCTION")
        rl_a.info("Agents: agent0 (capability) → agent1 (tables) → agent2 (columns) "
                  "→ categorical_profiler → agent2_enricher → agent3 (joins)")
    except Exception as _le:
        logger.debug("[KBRunLog] Segment A start log error: %s", _le)
        rl_a = None

    async with db_manager.SessionLocal() as db:
        governed_schema_snapshot = kwargs.get("schema_snapshot")
        resolved_ddl, resolved_sop = await _resolve_ddl_and_sop(
            db, company_code, connection_id, user_id, plan, ddl_input=ddl, sop_input=sop
        )

        if not resolved_ddl:
            logger.warning("[SEGMENT A] Empty DDL for run_id=%s company=%s connection_id=%s",
                           run_id, company_code, connection_id)

        # Build dialect-aware executor if available
        from services.agent_connection_utils import build_db_executor
        db_executor = await build_db_executor(
            db=db,
            connection_id=connection_id,
            db_executor_override=kwargs.get("db_executor") or kwargs.get("db_engine"),
        )

        # 1. Build and invoke Segment A LangGraph pipeline
        pipeline_a = build_segment_a_pipeline()
        _affected = list(getattr(plan, "affected_tables", None) or []) if plan else []
        if plan and plan.mode == "ddl_update" and not _affected:
            _affected = sorted(
                set(getattr(plan, "new_tables", None) or [])
                | set(getattr(plan, "deleted_tables", None) or [])
                | set((getattr(plan, "new_columns", None) or {}).keys())
                | set((getattr(plan, "deleted_columns", None) or {}).keys())
                | set(getattr(plan, "changed_tables", None) or [])
            )
        logger.info(
            "[VALUE_UPDATE][segment_a] initial_state pipeline_mode=%s affected_tables(%d)=%s",
            plan.mode if plan else "fresh", len(_affected), _affected,
        )
        initial_state = {
            "ddl": resolved_ddl,
            "sop": resolved_sop,
            "doc_context": doc_context,
            "company_code": company_code,
            "connection_id": connection_id,
            "user_id": user_id,
            "run_id": run_id,
            "plan": plan,
            "pipeline_mode": plan.mode if plan else "fresh",
            "affected_tables": _affected,
            "db": db,
            "db_engine": db_executor,
            "dialect": (
                getattr(plan, "db_type", None)
                or getattr(plan, "dialect", None)
                or (governed_schema_snapshot.get("dialect") if isinstance(governed_schema_snapshot, dict) else None)
                or "mysql"
            ),
            "_progress_callback": progress_callback,
            "sop_doc_hashes": plan.new_doc_hashes if plan else {},
            "new_sop_hashes": plan.new_doc_hashes if plan else {},
            "constraints": [],
            "metrics": [],
            "derivedlogic": [],
            "businessrules": [],
            "rolemappings": [],
            "flows": [],
            "_agent_timings": {},
        }

        try:
            state = await pipeline_a.ainvoke(initial_state)
        except Exception as exc:
            logger.exception("[SEGMENT A] Execution failed for run_id=%s: %s", run_id, exc)
            from knowledge_base.governance import run_service
            if await run_service.check_cancellation_requested(
                db,
                run_id=run_id,
                company_code=company_code,
                connection_id=connection_id,
            ):
                await db.rollback()
                return SegmentResult(
                    status="cancelled",
                    next_gate=None,
                    gate_has_items=False,
                    sse_events_emitted=0,
                    error=f"Cancellation during Segment A execution: {exc}",
                )
            # ── Narrative log: Segment A FAILED ────────────────────────────────────────
            try:
                if rl_a:
                    rl_a.section("SEGMENT A — FAILED")
                    rl_a.error(f"Error type    : {type(exc).__name__}")
                    rl_a.error(f"Error message : {exc}")
                    rl_a.error("Failed state  : segment_a_running")
                    rl_a.info("Run has been marked FAILED in the database.")
                    rl_a.info("Check Docker logs for the full traceback.")
                close_kb_run_log(run_id)
            except Exception:
                pass
            try:
                await run_service.mark_failed(
                    db,
                    run_id=run_id,
                    company_code=company_code,
                    connection_id=connection_id,
                    error_class=type(exc).__name__,
                    error_message=str(exc),
                    failed_state="segment_a_running",
                )
            except Exception:
                logger.exception("[SEGMENT A] Failed to mark governed run failed for run_id=%s", run_id)
            # Update artifact to error status
            artifact = await _get_or_create_pipeline_artifact(
                db,
                company_code=company_code,
                connection_id=connection_id,
            )
            artifact.run_id = run_id
            artifact.pipeline_status = "error"
            artifact.updated_at = utcnow()
            await db.commit()

            return SegmentResult(
                status="error",
                next_gate=None,
                gate_has_items=False,
                sse_events_emitted=0,
                error=str(exc),
            )

        from knowledge_base.governance import run_service
        if await run_service.check_cancellation_requested(
            db,
            run_id=run_id,
            company_code=company_code,
            connection_id=connection_id,
        ):
            await db.rollback()
            return SegmentResult(
                status="cancelled",
                next_gate=None,
                gate_has_items=False,
                sse_events_emitted=0,
                error="Cancellation requested after Segment A ainvoke",
            )

        # Extract components from state
        tables = state.get("tables") or []
        columns = state.get("columns") or []
        relationships = (
            state.get("confident_relationships")
            or state.get("relationships")
            or state.get("relationship_annotations")
            or []
        )
        join_questions = state.get("join_clarification_queue") or []

        logger.info(
            "[SEGMENT A] State extracted: %d tables, %d columns, %d relationships, %d join questions",
            len(tables), len(columns), len(relationships), len(join_questions)
        )

        # ── Narrative log: Segment A agent results ───────────────────────────
        try:
            if rl_a:
                rl_a.banner("LangGraph Pipeline Complete — Agent Extraction Results")
                table_annotations = state.get("table_annotations") or []
                rl_a.stat("Tables selected for analysis", len(tables))
                rl_a.stat("Tables successfully annotated (agent1)", len(table_annotations))
                rl_a.stat("Columns extracted (agent2)", len(columns))
                n_cat = len(state.get("categorical_profiles") or {})
                rl_a.stat("Categorical column profiles", n_cat)
                rl_a.stat("Joins/relationships found (agent3)", len(relationships))
                rl_a.stat("Ambiguous joins → Gate 1 queue (agent3)", len(join_questions))
                # Show table names
                tbl_names = [t.get("table_name") or t.get("tablename", "") for t in tables if isinstance(t, dict)]
                tbl_names = [n for n in tbl_names if n]
                if tbl_names:
                    rl_a.record_list("Tables identified", sorted(tbl_names))
                # Show relationship summary
                if relationships:
                    rel_summary = [
                        f"{r.get('left_table','?')}.{r.get('left_column','?')} → "
                        f"{r.get('right_table','?')}.{r.get('right_column','?')}"
                        for r in relationships[:20] if isinstance(r, dict)
                    ]
                    rl_a.record_list("Confident joins staged", rel_summary, max_shown=20)
        except Exception as _le:
            logger.debug("[KBRunLog] Segment A results log error: %s", _le)

        from knowledge_base.governance import (
            run_service,
            staging_service,
            claim_service,
            question_service,
            relationship_validator,
        )
        from knowledge_base.governance.schema_catalog import SchemaCatalog
        from knowledge_base.governance.constants import (
            WorkflowState,
            GovernanceState,
            ApprovalStatus,
            Gate,
        )
        from knowledge_base.governance.utils import generate_entity_key, generate_relationship_key
        from knowledge_base.governance.utils import generate_claim_id

        catalog_source = governed_schema_snapshot or (plan.snapshot if plan else None)
        catalog = SchemaCatalog.from_snapshot(catalog_source or {})
        if not catalog.tables:
            state_tables: Dict[str, Dict[str, Any]] = {}
            for table in tables:
                table_name = str(table.get("table_name") or table.get("tablename") or "").strip()
                if table_name:
                    state_tables[table_name] = {"columns": []}
            for column in columns:
                table_name = str(column.get("table") or column.get("table_name") or "").strip()
                column_name = str(column.get("column") or column.get("name") or "").strip()
                if table_name and column_name and table_name in state_tables:
                    state_tables[table_name]["columns"].append({
                        "name": column_name,
                        "type": column.get("datatype") or column.get("type") or "TEXT",
                        "nullable": column.get("nullable", True),
                        "is_primary_key": column.get("is_primary", False),
                        "is_unique": column.get("is_unique", False),
                        "comment": column.get("comment"),
                    })
            catalog_source = {"dialect": initial_state["dialect"], "tables": state_tables}
            catalog = SchemaCatalog.from_snapshot(catalog_source)

        # Agent-discovered DDL relationships may be newer than the persisted
        # snapshot.  Persisted nested FKs are already normalized by SchemaCatalog.
        ddl_fks: List[Dict[str, Any]] = []
        for r in (state.get("relationships") or []):
            if isinstance(r, dict) and r.get("origin") == "ddl":
                ddl_fks.append(r)

        catalog.add_foreign_keys(ddl_fks)

        # The persisted Stage 0 snapshot owns source metadata; Agent 1/2 add
        # key facts parsed from DDL. Merge those facts into the same catalog so
        # identity proposals and downstream validation see one technical truth.
        for column in columns:
            table_name = str(column.get("table") or column.get("table_name") or "").strip()
            column_name = str(column.get("column") or column.get("name") or "").strip()
            table_spec = catalog.get_table(table_name)
            column_spec = table_spec.get_column(column_name) if table_spec else None
            if column_spec:
                column_spec.is_primary_key = bool(
                    column_spec.is_primary_key
                    or column.get("is_primary")
                    or column.get("primary_key")
                )
                column_spec.is_unique = bool(column_spec.is_unique or column.get("is_unique"))
                column_spec.is_sensitive = bool(column_spec.is_sensitive or column.get("is_sensitive"))

        from knowledge_base.governance.technical_understanding import (
            build_stage2_outputs,
            collect_relationship_evidence,
            profile_catalog,
        )
        from knowledge_base.governance.utils import compute_schema_fingerprint

        catalog_dialect = str(getattr(catalog, "dialect", "") or "").lower()
        is_mongo_catalog = catalog_dialect == "mongodb"

        schema_fp_early = (
            getattr(plan, "schema_fingerprint", "")
            or compute_schema_fingerprint(SchemaCatalog.normalize_snapshot(catalog_source or {}))
        )
        from knowledge_base.governance.pipeline_cache_service import (
            load_cached_table_profiles,
            store_cached_table_profiles,
        )
        cached_profiles = await load_cached_table_profiles(
            connection_id,
            schema_fp_early,
            list(catalog.tables.keys()),
        )

        persisted_checkpoint = kwargs.get("stage2_checkpoint") or {}
        checkpoint_status = persisted_checkpoint.get("status")
        existing_profiles = (
            persisted_checkpoint.get("profiles", {})
            if checkpoint_status in {"profiling", "relationship_evidence"}
            else {}
        )
        existing_profiles = {**cached_profiles, **existing_profiles}
        existing_relationship_evidence = (
            persisted_checkpoint.get("relationship_evidence", [])
            if checkpoint_status == "relationship_evidence"
            else []
        )
        checkpoint_profiles = dict(existing_profiles)
        logger.info(
            "[STAGE2] technical profiling start run_id=%s tables=%d resumed_tables=%d mongo=%s",
            run_id, len(catalog.tables), len(existing_profiles), is_mongo_catalog,
        )

        async def persist_profile_checkpoint(table_name: str, profile: Dict[str, Any]) -> None:
            checkpoint_profiles[table_name] = profile
            await db.execute(
                update(KBPipelineRun)
                .where(
                    KBPipelineRun.run_id == run_id,
                    KBPipelineRun.company_code == company_code,
                    KBPipelineRun.connection_id == connection_id,
                    KBPipelineRun.workflow_state == WorkflowState.SEGMENT_A_EXECUTING.value,
                )
                .values(
                    stage2_output_json=json.dumps({
                        "version": 1,
                        "status": "profiling",
                        "profiles": checkpoint_profiles,
                    }, default=str),
                    last_progress_at=utcnow(),
                )
            )
            await db.commit()
            logger.info(
                "[STAGE2] profile checkpoint run_id=%s table=%s status=%s "
                "sampled_columns=%d sensitive_columns_skipped=%d completed_tables=%d/%d",
                run_id,
                table_name,
                profile.get("status", "unknown"),
                sum(1 for value in (profile.get("columns") or {}).values() if value.get("status") != "blocked"),
                len(profile.get("sensitive_columns_skipped") or []),
                len(checkpoint_profiles),
                len(catalog.tables),
            )
            from knowledge_base.governance.progress_tracker import record_unit_progress
            await record_unit_progress(
                run_id,
                WorkflowState.SEGMENT_A_EXECUTING.value,
                node="technical_understanding",
                label="Profiling technical evidence",
                completed=len(checkpoint_profiles),
                total=len(catalog.tables),
            )

        from config.settings import (
            KB_PROFILE_CONCURRENCY,
            KB_PROFILE_LARGE_CATALOG_THRESHOLD,
            KB_RELATIONSHIP_EVIDENCE_CONCURRENCY,
            KB_RELATIONSHIP_EVIDENCE_TIMEOUT_BASE,
        )
        table_count = len(catalog.tables)
        profile_concurrency = (
            KB_PROFILE_CONCURRENCY
            if table_count > KB_PROFILE_LARGE_CATALOG_THRESHOLD
            else 4
        )
        if is_mongo_catalog:
            # pymongo pools cannot run SQL COUNT/sample probes — catalog-only profiles
            # still count as ProfileEvidence (status=skipped, not unavailable/blocked).
            logger.info(
                "[STAGE2] skipping SQL technical profiling for mongodb run_id=%s tables=%d",
                run_id,
                table_count,
            )
            table_profiles = {
                table.name: {
                    "status": "skipped",
                    "reason": "mongodb_sql_probes_skipped",
                    "sample_limit": 0,
                    "row_count": None,
                    "columns": {},
                }
                for table in catalog.tables.values()
            }
            relationship_evidence = []
        else:
            table_profiles = await profile_catalog(
                db_executor,
                catalog,
                existing_profiles=existing_profiles,
                checkpoint_callback=persist_profile_checkpoint,
                concurrency=profile_concurrency,
            )
        profile_status_counts = {
            status: sum(1 for value in table_profiles.values() if value.get("status") == status)
            for status in ("complete", "partial", "skipped", "unavailable")
        }
        logger.info(
            "[STAGE2] profiling complete run_id=%s complete=%d partial=%d skipped=%d blocked=%d",
            run_id,
            profile_status_counts["complete"],
            profile_status_counts["partial"],
            profile_status_counts["skipped"],
            profile_status_counts["unavailable"],
        )
        await store_cached_table_profiles(connection_id, schema_fp_early, table_profiles)
        relationship_candidates = [dict(item) for item in relationships if isinstance(item, dict)]
        for question in join_questions:
            left_table = question.get("left_table") if isinstance(question, dict) else getattr(question, "left_table", "")
            left_column = question.get("left_column") if isinstance(question, dict) else getattr(question, "left_column", "")
            targets = question.get("candidate_targets") if isinstance(question, dict) else getattr(question, "candidate_targets", None)
            for target in targets or []:
                target_data = target if isinstance(target, dict) else target.model_dump()
                relationship_candidates.append({
                    "left_table": left_table,
                    "left_column": left_column,
                    **target_data,
                })
        from knowledge_base.governance.progress_tracker import record_unit_progress
        evidence_started = time.monotonic()

        async def persist_relationship_checkpoint(
            completed: int,
            total: int,
            current_evidence: List[Dict[str, Any]],
        ) -> None:
            await record_unit_progress(
                run_id,
                WorkflowState.SEGMENT_A_EXECUTING.value,
                node="technical_understanding",
                label="Validating relationship evidence",
                completed=completed,
                total=total,
            )
            processed = current_evidence[:completed]
            await db.execute(
                update(KBPipelineRun)
                .where(
                    KBPipelineRun.run_id == run_id,
                    KBPipelineRun.company_code == company_code,
                    KBPipelineRun.connection_id == connection_id,
                    KBPipelineRun.workflow_state == WorkflowState.SEGMENT_A_EXECUTING.value,
                )
                .values(
                    stage2_output_json=json.dumps({
                        "version": 1,
                        "status": "relationship_evidence",
                        "profiles": table_profiles,
                        "relationship_evidence": processed,
                        "completed_relationships": completed,
                        "total_relationships": total,
                    }, default=str),
                    last_progress_at=utcnow(),
                )
            )
            await db.commit()
            logger.info(
                "[STAGE2] relationship evidence checkpoint run_id=%s completed=%d/%d "
                "complete=%d partial=%d elapsed_seconds=%.1f",
                run_id,
                completed,
                total,
                sum(1 for item in processed if item.get("evidence_status") == "complete"),
                sum(1 for item in processed if item.get("evidence_status") != "complete"),
                time.monotonic() - evidence_started,
            )

        candidate_count = len(relationship_candidates)
        relationship_evidence_timeout = min(
            900.0,
            KB_RELATIONSHIP_EVIDENCE_TIMEOUT_BASE + (0.2 * candidate_count),
        )
        if is_mongo_catalog:
            relationship_evidence = []
            logger.info(
                "[STAGE2] skipping SQL relationship evidence for mongodb run_id=%s",
                run_id,
            )
        else:
            relationship_evidence = await collect_relationship_evidence(
                db_executor,
                catalog,
                table_profiles,
                relationship_candidates,
                existing_evidence=existing_relationship_evidence,
                progress_callback=persist_relationship_checkpoint,
                concurrency=KB_RELATIONSHIP_EVIDENCE_CONCURRENCY,
                overall_timeout_seconds=relationship_evidence_timeout,
            )
        logger.info(
            "[STAGE2] relationship evidence run_id=%s candidates=%d complete=%d partial=%d "
            "key_backed=%d",
            run_id,
            len(relationship_evidence),
            sum(1 for item in relationship_evidence if item.get("evidence_status") == "complete"),
            sum(1 for item in relationship_evidence if item.get("evidence_status") != "complete"),
            sum(1 for item in relationship_evidence if item.get("key_backed")),
        )
        relationship_evidence_by_key = {
            (item["left_table"], item["left_column"], item["right_table"], item["right_column"]): item
            for item in relationship_evidence
        }
        stage2_outputs = build_stage2_outputs(
            catalog,
            schema_fingerprint=(
                getattr(plan, "schema_fingerprint", "")
                or compute_schema_fingerprint(SchemaCatalog.normalize_snapshot(catalog_source or {}))
            ),
            table_profiles=table_profiles,
            relationship_count=len(relationship_candidates),
            relationship_evidence=relationship_evidence,
            verified_at=utcnow().isoformat(),
        )
        source_comment_by_location = {
            (
                item["location"]["table"],
                item["location"].get("column"),
            ): item
            for item in stage2_outputs["source_comments"]
        }
        summary = stage2_outputs["discovery_summary"]
        logger.info(
            "[STAGE2] discovery summary run_id=%s tables=%d columns=%d relationships=%d "
            "unresolved_identities=%d sensitive_proposals=%d source_comments=%d",
            run_id,
            summary["tables_discovered"],
            summary["columns_discovered"],
            summary["relationships_proposed"],
            summary["unresolved_identities"],
            summary["sensitive_columns_proposed"],
            summary["source_comments_found"],
        )

        # Build lookup maps for rich table and column annotations (from Agent 1 & Agent 2C)
        table_annotation_by_name: Dict[str, Dict[str, Any]] = {}
        for rec in (state.get("table_annotations") or []):
            if isinstance(rec, dict) and isinstance(rec.get("structureddata"), dict):
                t_n = rec["structureddata"].get("tablename")
                if t_n:
                    table_annotation_by_name[str(t_n).casefold()] = rec

        column_annotation_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for rec in (state.get("column_annotations") or []):
            if isinstance(rec, dict) and isinstance(rec.get("structureddata"), dict):
                tbl = rec["structureddata"].get("table")
                col = rec["structureddata"].get("column")
                if tbl and col:
                    column_annotation_by_key[(str(tbl).casefold(), str(col).casefold())] = rec

        entity_proposals: List[Dict[str, Any]] = []
        ddl_scoped = bool(plan and plan.mode == "ddl_update")
        affected_record_keys = set(getattr(plan, "affected_record_keys", None) or [])
        new_tables = set(getattr(plan, "new_tables", None) or [])
        new_columns = {
            table: set(columns)
            for table, columns in (getattr(plan, "new_columns", None) or {}).items()
        }

        # 2. Collect table proposals
        for t in tables:
            t_name = str(t.get("table_name") or "").strip()
            if not t_name:
                continue

            t_ann = table_annotation_by_name.get(t_name.casefold())
            t_ann_struct = t_ann.get("structureddata") if t_ann and isinstance(t_ann.get("structureddata"), dict) else {}

            # Helper to pick first non-trivial description candidate (not equal to table name and >= 10 chars)
            candidates = [
                (t_ann and t_ann.get("embeddingtext")),
                t.get("embeddingtext"),
                t_ann_struct.get("business_purpose"),
                t_ann_struct.get("annotations", {}).get("businesspurpose") if isinstance(t_ann_struct.get("annotations"), dict) else None,
                t.get("structureddata", {}).get("business_purpose") if isinstance(t.get("structureddata"), dict) else None,
                t.get("structureddata", {}).get("annotations", {}).get("businesspurpose") if isinstance(t.get("structureddata"), dict) else None,
            ]
            valid_prose = next(
                (str(c).strip() for c in candidates if isinstance(c, str) and c.strip() and c.strip().lower() != t_name.lower() and len(c.strip()) >= 10),
                f"Table {t_name} [{t.get('table_type', 'unknown')}]",
            )

            ai_desc = valid_prose
            catalog_table = catalog.get_table(t_name)
            source_desc = (
                (catalog_table.comment if catalog_table else None)
                or t.get("comment")
                or t_ann_struct.get("source_description")
            )

            t_ann_labels = t_ann_struct.get("annotations") if isinstance(t_ann_struct.get("annotations"), dict) else {}
            t_struct = t.get("structureddata") if isinstance(t.get("structureddata"), dict) else {}
            t_struct_labels = t_struct.get("annotations") if isinstance(t_struct.get("annotations"), dict) else {}
            bus_name = (
                t_ann_struct.get("semanticname")
                or t_ann_struct.get("businessname")
                or t_ann_struct.get("semanticlabel")
                or t_ann_labels.get("semanticname")
                or t_ann_labels.get("semanticlabel")
                or t_struct.get("semanticname")
                or t_struct.get("businessname")
                or t_struct_labels.get("semanticname")
                or t_struct_labels.get("semanticlabel")
                or t_struct.get("tablename")
                or t_name
            )

            ev_json = dict(t) if isinstance(t, dict) else {}
            if t_ann:
                ev_json["semantic_annotation"] = {
                    "id": t_ann.get("id"),
                    "sourceagent": t_ann.get("sourceagent"),
                    "confidence": t_ann.get("confidence"),
                    "llm_enriched": t_ann.get("llm_enriched"),
                }
                ev_json["semantic_attributes"] = t_ann_struct
            if "columns" in t_ann_struct:
                ev_json["columns"] = t_ann_struct["columns"]
            technical_table = stage2_outputs["tables"].get(t_name, {})
            ev_json["technical_understanding"] = {
                "output_type": "CatalogTable",
                "catalog_table": technical_table.get("catalog_table"),
                "source_comment": technical_table.get("source_comment"),
                "source_comment_evidence": source_comment_by_location.get((t_name, None)),
                "entity_identity_proposal": technical_table.get("entity_identity_proposal"),
            }
            # Stage 4 regenerates business meaning after Gate 1. Preserve this
            # early Agent 1 prose only as non-authoritative legacy evidence.
            ev_json["legacy_pre_gate_ai_description"] = ai_desc

            r_key = generate_entity_key("table", t_name)
            if ddl_scoped and r_key not in affected_record_keys and t_name not in new_tables:
                continue
            entity_proposals.append({
                "record_key": r_key,
                "entity_type": "table",
                "table_name": t_name,
                "business_name": bus_name,
                "source_description": source_desc,
                "evidence_json": ev_json,
                "profile_json": technical_table.get("profile_evidence"),
            })

        cat_profiles = state.get("categorical_profiles") or {}

        # 3. Collect column proposals
        for c in columns:
            c_struct = c.get("structureddata") if isinstance(c, dict) and isinstance(c.get("structureddata"), dict) else c
            c_name = str(c_struct.get("column") or c_struct.get("name") or c.get("column") or c.get("name") or "").strip()
            c_table = str(c_struct.get("table") or c_struct.get("table_name") or c.get("table") or c.get("table_name") or "").strip()
            if not c_name or not c_table:
                continue

            c_ann = column_annotation_by_key.get((c_table.casefold(), c_name.casefold()))
            c_ann_struct = c_ann.get("structureddata") if c_ann and isinstance(c_ann.get("structureddata"), dict) else {}

            is_pk = bool(c_struct.get("is_primary"))

            key = f"{c_table}.{c_name}"
            is_cat = bool(c_struct.get("is_categorical") or c.get("is_categorical") or key in cat_profiles)
            cat_vals = cat_profiles.get(key) if key in cat_profiles else (c_struct.get("categorical_values") or c.get("categorical_values"))
            cat_vals_str = json.dumps(cat_vals, default=str) if cat_vals else None

            ai_desc = (
                (c_ann and c_ann.get("embeddingtext"))
                or c.get("embeddingtext")
                or c_struct.get("business_purpose")
                or c_struct.get("annotations", {}).get("businesspurpose")
                or c_ann_struct.get("business_purpose")
                or f"Column {c_table}.{c_name} ({c.get('datatype', 'TEXT')})"
            )

            catalog_column = None
            catalog_table = catalog.get_table(c_table)
            if catalog_table:
                catalog_column = catalog_table.get_column(c_name)
            source_desc = (
                (catalog_column.comment if catalog_column else None)
                or c.get("comment")
                or c_struct.get("comment")
                or c.get("description")
            )

            c_ann_labels = c_ann_struct.get("annotations") if isinstance(c_ann_struct.get("annotations"), dict) else {}
            c_struct_labels = c_struct.get("annotations") if isinstance(c_struct.get("annotations"), dict) else {}
            bus_name = (
                c_ann_struct.get("semanticlabel")
                or c_ann_struct.get("businessname")
                or c_ann_labels.get("semanticlabel")
                or c_ann_labels.get("semanticname")
                or c_struct.get("semanticlabel")
                or c_struct.get("business_name")
                or c_struct_labels.get("semanticlabel")
                or c_name
            )

            ev_json = dict(c) if isinstance(c, dict) else {"structureddata": c_struct}
            if c_ann:
                ev_json["semantic_annotation"] = {
                    "id": c_ann.get("id"),
                    "sourceagent": c_ann.get("sourceagent"),
                    "confidence": c_ann.get("confidence"),
                    "fallbackused": c_ann.get("fallbackused"),
                }
                ev_json["semantic_attributes"] = c_ann_struct

            technical_column = (
                stage2_outputs["tables"].get(c_table, {}).get("columns", {}).get(c_name, {})
            )
            classification = technical_column.get("classification_proposal") or {}
            ev_json["technical_understanding"] = {
                "output_type": "CatalogColumn",
                "catalog_column": technical_column.get("catalog_column"),
                "source_comment": technical_column.get("source_comment"),
                "source_comment_evidence": source_comment_by_location.get((c_table, c_name)),
                "data_classification_proposal": classification,
            }
            # Stage 4 regenerates business meaning after Gate 1. Preserve this
            # early Agent 2 prose only as non-authoritative legacy evidence.
            ev_json["legacy_pre_gate_ai_description"] = ai_desc

            r_key = generate_entity_key("column", c_table, c_name)
            if (
                ddl_scoped
                and r_key not in affected_record_keys
                and c_name not in new_columns.get(c_table, set())
                and c_table not in new_tables
            ):
                continue
            entity_proposals.append({
                "record_key": r_key,
                "entity_type": "column",
                "table_name": c_table,
                "column_name": c_name,
                "business_name": bus_name,
                "source_description": source_desc,
                "data_type": str(c.get("datatype") or "TEXT"),
                "is_primary_key": is_pk,
                "pk_source": str(c.get("pk_source") or "ddl"),
                "is_sensitive": classification.get("classification") == "sensitive",
                "is_categorical": is_cat,
                "categorical_values": cat_vals_str,
                "evidence_json": ev_json,
                "profile_json": technical_column.get("profile_evidence"),
            })

        await db.commit()

        # Batch upsert all entity proposals in short, retryable transactions
        await staging_service.bulk_upsert_entity_proposals(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            proposals=entity_proposals,
            batch_size=500,
            commit_each_batch=True,
        )


        # 4. Validate & stage relationship proposals (bulk batched writes)
        gate1_findings: List[Dict[str, Any]] = []
        staging_claims: List[Dict[str, Any]] = []
        staging_relationships: List[Dict[str, Any]] = []

        def _queue_relationship_staging(
            *,
            claim: Dict[str, Any],
            relationship: Dict[str, Any],
        ) -> None:
            staging_claims.append(claim)
            staging_relationships.append(relationship)

        for r in relationships:
            left_t = str(r.get("left_table") or "").strip()
            left_c = str(r.get("left_column") or "").strip()
            right_t = str(r.get("right_table") or "").strip()
            right_c = str(r.get("right_column") or "").strip()
            if not (left_t and left_c and right_t and right_c):
                continue
            # Drop same-endpoint / self-join edges before Gate1 staging.
            if left_t.lower() == right_t.lower() and left_c.lower() == right_c.lower():
                logger.warning(
                    "[SEGMENT A] Dropping same-endpoint relationship %s.%s → %s.%s",
                    left_t, left_c, right_t, right_c,
                )
                continue

            r_key = generate_relationship_key(left_t, left_c, right_t, right_c)
            r = dict(r)
            r["technical_evidence"] = relationship_evidence_by_key.get(
                (left_t, left_c, right_t, right_c), {}
            )
            if ddl_scoped and r_key not in affected_record_keys:
                continue
            rel_source_hash = str(r.get("_source_doc_hash") or r.get("source_doc_hash") or "")
            r_loc = r.get("_source_locator") or {
                "left_table": left_t,
                "left_column": left_c,
                "right_table": right_t,
                "right_column": right_c,
            }
            rel_claim_id = generate_claim_id(
                doc_hash=rel_source_hash or None,
                locator=r_loc,
                claim_type="relationship",
                subject_key=r_key,
            )
            val_res = relationship_validator.validate_relationship_candidate(catalog, r)

            gov_state = (
                GovernanceState.PENDING_APPROVAL.value
                if val_res.status == "accepted"
                else (
                    GovernanceState.REJECTED.value
                    if val_res.status == "invalid"
                    else GovernanceState.PENDING_CLARIFICATION.value
                )
            )
            approval_for_stage = (
                ApprovalStatus.REJECTED.value
                if val_res.status == "invalid"
                else ApprovalStatus.PENDING_REVIEW.value
            )
            val_payload = val_res.model_dump()
            _queue_relationship_staging(
                claim={
                    "claim_id": rel_claim_id,
                    "claim_type": "relationship",
                    "subject_key": r_key,
                    "source_kind": "document" if (rel_source_hash or r.get("origin") == "document") else "agent_proposal",
                    "claim_text": str(r.get("reason") or r.get("join_sql") or f"{left_t}.{left_c} joins {right_t}.{right_c}"),
                    "source_doc_hash": rel_source_hash or None,
                    "source_locator_json": r_loc,
                    "normalized_json": r,
                    "validation_status": "unvalidated",
                },
                relationship={
                    "record_key": r_key,
                    "left_table": left_t,
                    "left_column": left_c,
                    "right_table": right_t,
                    "right_column": right_c,
                    "relationship_type": str(r.get("edge_type") or r.get("type") or "INFERRED"),
                    "join_sql": r.get("join_sql"),
                    "join_type": str(r.get("join_type") or "INNER"),
                    "confidence_score": float(r.get("confidence", 0.0)),
                    "reason": str(r.get("reason") or val_res.reason),
                    "governance_state": gov_state,
                    "approval_status": approval_for_stage,
                    "evidence_json": r,
                    "source_claim_ids_json": [rel_claim_id],
                    "validation_json": val_payload,
                },
            )

            if val_res.status == "clarification_required":
                gate1_findings.append({
                    "subject_key": r_key,
                    "finding_code": val_res.finding_code,
                    "question_text": val_res.reason,
                    "status": val_res.status,
                    "linked_kind": "relationship",
                    "_linked_record_key": r_key,
                    "claim_id": rel_claim_id,
                    "allow_custom": False,
                    "schema_reality": {
                        "left_table": left_t,
                        "left_column": left_c,
                        "right_table": right_t,
                        "right_column": right_c,
                    },
                    "options": [
                        {
                            "option_id": f"{right_t}.{right_c}" if right_t and right_c else (right_t or "invalid"),
                            "label": f"Join {left_t}.{left_c} to {right_t}.{right_c}",
                            "value": {"right_table": right_t, "right_column": right_c},
                        }
                    ],
                })
            # invalid / non-overridable → staged with validation_json flags, no Gate 1 ask
        # 4a. Process unresolved-endpoint document relationships (Data-Loss Prevention)
        doc_unresolved_relationships = state.get("doc_unresolved_relationships") or []
        for r in doc_unresolved_relationships:
            left_t = str(r.get("left_table") or "").strip()
            left_c = str(r.get("left_column") or "").strip()
            right_t = str(r.get("right_table") or "").strip()
            right_c = str(r.get("right_column") or "").strip()
            rel_source_hash = str(r.get("_source_doc_hash") or r.get("source_doc_hash") or "")
            r_loc = r.get("_source_locator") or {
                "left_table": left_t or "unknown",
                "left_column": left_c or "unknown",
                "right_table": right_t or "unknown",
                "right_column": right_c or "unknown",
            }
            r_key = generate_relationship_key(left_t or "unknown", left_c or "unknown", right_t or "unknown", right_c or "unknown")
            rel_claim_id = generate_claim_id(
                doc_hash=rel_source_hash or None,
                locator=r_loc,
                claim_type="relationship",
                subject_key=r_key,
            )
            claim_text = str(r.get("reason") or f"Document claim: {left_t}.{left_c} -> {right_t}.{right_c}")
            _queue_relationship_staging(
                claim={
                    "claim_id": rel_claim_id,
                    "claim_type": "relationship",
                    "subject_key": r_key,
                    "source_kind": "document",
                    "claim_text": claim_text,
                    "source_doc_hash": rel_source_hash or None,
                    "source_locator_json": r_loc,
                    "normalized_json": r,
                    "validation_status": "invalid",
                    "validation_json": {
                        "status": "invalid",
                        "finding_code": "invalid_endpoint_document_claim",
                        "reason": f"Document claims join between {left_t}.{left_c} and {right_t}.{right_c}, but one or both endpoints were not found in schema snapshot",
                    },
                },
                relationship={
                    "record_key": r_key,
                    "left_table": left_t or "unknown",
                    "left_column": left_c or "unknown",
                    "right_table": right_t or "unknown",
                    "right_column": right_c or "unknown",
                    "relationship_type": "INFERRED",
                    "join_sql": (
                        f"{left_t}.{left_c} = {right_t}.{right_c}"
                        if left_t and left_c and right_t and right_c
                        else None
                    ),
                    "confidence_score": 1.0,
                    "reason": claim_text,
                    "governance_state": GovernanceState.REJECTED.value,
                    "approval_status": ApprovalStatus.REJECTED.value,
                    "evidence_json": r,
                    "source_claim_ids_json": [rel_claim_id],
                    "validation_json": {
                        "status": "invalid",
                        "finding_code": "invalid_endpoint_document_claim",
                        "reason": f"Document claims join between {left_t}.{left_c} and {right_t}.{right_c}, but one or both endpoints were not found in schema snapshot",
                        "flags": {
                            "structural_valid": False,
                            "semantic_valid": True,
                            "approved": False,
                            "sql_safe": False,
                        },
                    },
                },
            )
            # Missing endpoints are non-overridable — quarantine, do not ask Gate 1

        # 4b. Also process join_questions from Agent 3F's join_clarification_queue.
        # These contain ambiguous/uncertain joins that couldn't be confidently auto-staged.
        # Each candidate target is validated against the SchemaCatalog before staging.
        # Invalid (type-incompatible or missing-endpoint) candidates are skipped entirely —
        # they are never staged as selectable Gate 1 options.
        dropped_invalid_groups: List[Dict[str, Any]] = []
        for jq in join_questions:
            if isinstance(jq, dict):
                lt = str(jq.get("left_table", "")).strip()
                lc = str(jq.get("left_column", "")).strip()
                targets = jq.get("candidate_targets") or []
                q_kind = str(jq.get("question_kind", "low_confidence"))
            else:
                lt = getattr(jq, "left_table", "")
                lc = getattr(jq, "left_column", "")
                targets = getattr(jq, "candidate_targets") or []
                q_kind = getattr(jq, "question_kind", "low_confidence")

            if not lt or not lc or not targets:
                continue

            options = []
            linked_record_keys: List[str] = []
            claim_ids = []
            invalid_diagnostics: List[Dict[str, Any]] = []

            for t in targets:
                if isinstance(t, dict):
                    rt = str(t.get("right_table", "")).strip()
                    rc = str(t.get("right_column", "")).strip()
                    reason = str(t.get("reason") or t.get("confidence_reason") or "")
                    cand_conf = float(t.get("confidence", 0.5))
                else:
                    rt = str(getattr(t, "right_table", "")).strip()
                    rc = str(getattr(t, "right_column", "")).strip()
                    reason = str(getattr(t, "reason", "") or getattr(t, "confidence_reason", ""))
                    cand_conf = float(getattr(t, "confidence", 0.5))
                if not rt or not rc:
                    continue

                # --- Catalog admissibility gate (Fix 1) ---
                # Validate before staging; invalid candidates must never become
                # selectable Gate 1 options or reach the recommender.
                cand_for_validation = {
                    "left_table": lt,
                    "left_column": lc,
                    "right_table": rt,
                    "right_column": rc,
                    "relationship_type": "INFERRED",
                    "confidence": cand_conf,
                    "technical_evidence": relationship_evidence_by_key.get(
                        (lt, lc, rt, rc), {}
                    ),
                }
                cand_val = relationship_validator.validate_relationship_candidate(catalog, cand_for_validation)
                candidate_technical_evidence = cand_for_validation["technical_evidence"]
                if cand_val.status == "invalid":
                    invalid_diagnostics.append({
                        "left_table": lt,
                        "left_column": lc,
                        "right_table": rt,
                        "right_column": rc,
                        "finding_code": cand_val.finding_code,
                        "reason": cand_val.reason,
                        "details": cand_val.details,
                    })
                    logger.info(
                        "[SEGMENT A] Skipping invalid Agent 3F candidate %s.%s -> %s.%s: [%s] %s",
                        lt, lc, rt, rc, cand_val.finding_code, cand_val.reason,
                    )
                    continue  # do not stage this candidate; do not add to Gate 1 options
                # --- end catalog admissibility gate ---

                r_key = generate_relationship_key(lt, lc, rt, rc)
                rel_claim_id = generate_claim_id(
                    doc_hash=None,
                    locator={"left_table": lt, "left_column": lc, "right_table": rt, "right_column": rc},
                    claim_type="relationship",
                    subject_key=r_key,
                )
                join_sql = f"{lt}.{lc} = {rt}.{rc}" if lt and lc and rt and rc else None
                _queue_relationship_staging(
                    claim={
                        "claim_id": rel_claim_id,
                        "claim_type": "relationship",
                        "subject_key": r_key,
                        "source_kind": "agent_proposal",
                        "claim_text": reason or f"{lt}.{lc} may join to {rt}.{rc}",
                        "source_locator_json": {
                            "left_table": lt,
                            "left_column": lc,
                            "right_table": rt,
                            "right_column": rc,
                            "question_kind": q_kind,
                        },
                        "normalized_json": t if isinstance(t, dict) else {},
                        "validation_status": "unvalidated",
                    },
                    relationship={
                        "record_key": r_key,
                        "left_table": lt,
                        "left_column": lc,
                        "right_table": rt,
                        "right_column": rc,
                        "relationship_type": "INFERRED",
                        "join_sql": join_sql,
                        "confidence_score": round(cand_conf, 3),
                        "reason": reason,
                        "governance_state": GovernanceState.PENDING_CLARIFICATION.value,
                        "validation_json": cand_val.model_dump(),
                        "evidence_json": {
                            **(t if isinstance(t, dict) else {
                                "left_table": lt,
                                "left_column": lc,
                                "right_table": rt,
                                "right_column": rc,
                            }),
                            "technical_evidence": candidate_technical_evidence,
                        },
                        "source_claim_ids_json": [rel_claim_id],
                    },
                )

                linked_record_keys.append(r_key)
                claim_ids.append(rel_claim_id)
                options.append({
                    "option_id": f"{rt}.{rc}" if rt and rc else (rt or "invalid"),
                    "label": f"Join {lt}.{lc} to {rt}.{rc}",
                    "value": {"right_table": rt, "right_column": rc},
                    "evidence": {
                        "origin": "agent_proposal",
                        "confidence": cand_conf,
                        "catalog_validation_status": cand_val.status,
                        "catalog_validation_reason": cand_val.reason,
                        "catalog_validation_finding_code": cand_val.finding_code,
                    },
                })

            if not options:
                # All Agent 3F candidates for this source column were schema-invalid.
                # Auto-reject: no Gate 1 question is emitted.
                if invalid_diagnostics:
                    dropped_invalid_groups.append({
                        "left_table": lt,
                        "left_column": lc,
                        "candidate_count": len(invalid_diagnostics),
                        "diagnostics": invalid_diagnostics,
                    })
                    logger.warning(
                        "[SEGMENT A] All Agent 3F candidates for %s.%s are schema-invalid — "
                        "no Gate 1 question created. Diagnostics: %s",
                        lt, lc, invalid_diagnostics,
                    )
                continue

            gate1_findings.append({
                "subject_key": generate_relationship_key(lt, lc, options[0]["value"]["right_table"], options[0]["value"]["right_column"]),
                "finding_code": "multiple_valid_targets" if len(options) > 1 else q_kind,
                "question_text": f"{lt}.{lc} joins to {len(options)} possible tables." if len(options) > 1 else f"Should {lt}.{lc} be joined to {options[0]['value']['right_table']}.{options[0]['value']['right_column']}?",
                "linked_kind": "relationship",
                "_linked_record_keys": linked_record_keys,
                "claim_id": claim_ids[0] if len(claim_ids) == 1 else None,
                "claim_ids": claim_ids,
                "allow_custom": False,
                "schema_reality": {
                    "left_table": lt,
                    "left_column": lc,
                },
                "options": options,
            })

        rel_by_key = await staging_service.bulk_stage_relationship_bundle(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            claims=staging_claims,
            relationships=staging_relationships,
            batch_size=500,
            commit_each_batch=True,
        )
        logger.info(
            "[SEGMENT A] Bulk relationship staging complete run_id=%s claims=%d relationships=%d",
            run_id,
            len(staging_claims),
            len(rel_by_key),
        )

        for finding in gate1_findings:
            linked_record_key = finding.pop("_linked_record_key", None)
            if linked_record_key:
                rel = rel_by_key.get(linked_record_key)
                if rel and rel.id is not None:
                    finding["linked_id"] = rel.id
            linked_record_keys = finding.pop("_linked_record_keys", None)
            if linked_record_keys:
                finding["linked_ids"] = [
                    rel_by_key[key].id
                    for key in linked_record_keys
                    if key in rel_by_key and rel_by_key[key].id is not None
                ]
                if len(finding["linked_ids"]) == 1:
                    finding["linked_id"] = finding["linked_ids"][0]

        # 5. Merge gate1_findings by (lt, lc) — multi_target grouping
        grouped: Dict[Tuple[str, str], List[Dict]] = defaultdict(list)
        for f in gate1_findings:
            key = (f["schema_reality"]["left_table"], f["schema_reality"]["left_column"])
            grouped[key].append(f)

        merged_findings = []
        for key, group in grouped.items():
            if len(group) > 1:
                all_linked_ids = []
                all_claim_ids = []
                merged_options = []
                for f in group:
                    lids = f.get("linked_ids")
                    if lids:
                        all_linked_ids.extend(lids)
                    elif f.get("linked_id") is not None:
                        all_linked_ids.append(f["linked_id"])
                    cids = f.get("claim_ids")
                    if cids:
                        all_claim_ids.extend(cids)
                    elif f.get("claim_id"):
                        all_claim_ids.append(f["claim_id"])
                    seen_opt_ids = set()
                    for opt in (f.get("options") or []):
                        opt_id = opt.get("option_id")
                        if opt.get("value") and opt_id not in seen_opt_ids:
                            seen_opt_ids.add(opt_id)
                            merged_options.append(opt)
                merged_findings.append({
                    "subject_key": group[0]["subject_key"],
                    "finding_code": "multiple_valid_targets",
                    "question_text": f"{key[0]}.{key[1]} joins to {len(merged_options)} possible tables.",
                    "linked_kind": "relationship",
                    "linked_ids": all_linked_ids,
                    "claim_ids": all_claim_ids,
                    "allow_custom": False,
                    "schema_reality": {"left_table": key[0], "left_column": key[1]},
                    "options": merged_options,
                })
            else:
                merged_findings.append(group[0])

        # 6. Populate Gate 1 (kb_hitl_queue) via question_service
        q_count = await question_service.generate_and_persist_gate1_questions(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            findings=merged_findings,
            catalog=catalog,
        )

        remaining_unresolved = max(
            0, len(join_questions) - q_count - len(dropped_invalid_groups)
        )
        # Never quietly skip unresolved ambiguous joins: pause when questions exist;
        # otherwise mark join_ready=false for the readiness contract.
        join_ready = remaining_unresolved <= 0

        # ── Narrative log: staging summary ───────────────────────────────────
        try:
            if rl_a:
                rl_a.banner("Staging & Governance Queue Results")
                n_entity_props = sum(
                    1 for ep in entity_proposals if ep.get("entity_type") == "table"
                )
                n_col_props = sum(
                    1 for ep in entity_proposals if ep.get("entity_type") == "column"
                )
                rl_a.stat("Table entity proposals staged", n_entity_props)
                rl_a.stat("Column entity proposals staged", n_col_props)
                rl_a.stat("Relationship proposals staged (confident)", len(relationships))
                rl_a.stat("Ambiguous joins in 3F queue", len(join_questions))
                rl_a.stat("Gate 1 clarification questions generated", q_count)
                rl_a.stat("Ambiguous groups dropped (all candidates schema-invalid)", len(dropped_invalid_groups))
                rl_a.stat("Remaining unresolved ambiguous groups", remaining_unresolved)
                rl_a.stat("join_ready", "true" if join_ready else "false")
                rl_a.info(
                    f"Join reconciliation: 3F queue {len(join_questions)} = "
                    f"Gate 1 questions {q_count} + all-invalid dropped "
                    f"{len(dropped_invalid_groups)} + unresolved {remaining_unresolved}"
                )
                if dropped_invalid_groups:
                    drop_lines = []
                    for grp in dropped_invalid_groups:
                        reasons = "; ".join(
                            f"{d.get('right_table')}.{d.get('right_column')}: {d.get('finding_code')} ({d.get('reason')})"
                            for d in (grp.get("diagnostics") or [])[:5]
                        )
                        drop_lines.append(
                            f"{grp.get('left_table')}.{grp.get('left_column')} "
                            f"({grp.get('candidate_count')} candidates) — {reasons}"
                        )
                    rl_a.record_list("Dropped all-invalid ambiguous joins", drop_lines, max_shown=20)
                if q_count > 0:
                    rl_a.warning(
                        f"Pipeline is PAUSING — waiting for human answers to {q_count} Gate 1 join question(s)"
                    )
                elif remaining_unresolved > 0:
                    rl_a.warning(
                        f"Ambiguous joins remain unresolved ({remaining_unresolved}) with no Gate 1 "
                        "questions — advancing with join_ready=false (NL-SQL will block until fixed)"
                    )
                else:
                    rl_a.ok("No Gate 1 clarification needed — advancing directly to Segment B1")
        except Exception as _le:
            logger.debug("[KBRunLog] Segment A gate1 log error: %s", _le)

        try:
            if rl_a:
                rl_a.banner("Field-population samples (5 per record kind)")
            table_props = [ep for ep in entity_proposals if ep.get("entity_type") == "table"]
            col_props = [ep for ep in entity_proposals if ep.get("entity_type") == "column"]
            log_field_samples(
                run_id=run_id,
                kind="entity.table",
                records=table_props,
                fields=["table_name", "business_name", "source_description"],
                name_key="table_name",
                run_log=rl_a,
            )
            log_field_samples(
                run_id=run_id,
                kind="entity.column",
                records=col_props,
                fields=["table_name", "column_name", "business_name", "source_description", "data_type"],
                name_key="column_name",
                run_log=rl_a,
            )
            log_field_samples(
                run_id=run_id,
                kind="relationship",
                records=relationships if isinstance(relationships, list) else [],
                fields=["left_table", "left_column", "right_table", "right_column", "join_sql", "join_type", "edge_type", "reason"],
                name_key="join_sql",
                run_log=rl_a,
            )
        except Exception as _le:
            logger.warning("[KB-FIELD-SAMPLE] Segment A sample log error: %s", _le)

        if await run_service.check_cancellation_requested(
            db,
            run_id=run_id,
            company_code=company_code,
            connection_id=connection_id,
        ):
            await db.rollback()
            return SegmentResult(
                status="cancelled",
                next_gate=None,
                gate_has_items=False,
                sse_events_emitted=0,
                error="Cancellation requested before Segment A final transition",
            )

        if not stage2_outputs["complete"]:
            stage2_blocking_reason = (
                stage2_outputs.get("blocking_reason") or "stage2_outputs_incomplete"
            )
            logger.error(
                "[STAGE2] readiness blocked run_id=%s connection_id=%s reason=%s "
                "missing_outputs=%s profile_coverage=%s",
                run_id,
                connection_id,
                stage2_blocking_reason,
                stage2_outputs["missing_outputs"],
                stage2_outputs["discovery_summary"]["profile_coverage"],
            )
            await run_service.mark_failed(
                db,
                run_id=run_id,
                company_code=company_code,
                connection_id=connection_id,
                error_class="Stage2OutputsIncomplete",
                error_message="Technical discovery did not produce every required governed output.",
                failed_state=WorkflowState.SEGMENT_A_EXECUTING.value,
                blocking_reason=stage2_blocking_reason,
            )
            await db.commit()
            return SegmentResult(
                status="error",
                next_gate=None,
                gate_has_items=False,
                error="Stage 2 outputs incomplete; retry from the Segment A checkpoint.",
            )

        await db.execute(
            update(KBPipelineRun)
            .where(
                KBPipelineRun.run_id == run_id,
                KBPipelineRun.company_code == company_code,
                KBPipelineRun.connection_id == connection_id,
                KBPipelineRun.workflow_state == WorkflowState.SEGMENT_A_EXECUTING.value,
            )
            .values(
                stage2_output_json=json.dumps({
                    **{
                        key: value for key, value in stage2_outputs.items()
                        if key not in {"tables", "discovery_summary"}
                    },
                    "unresolved_ambiguous_joins": remaining_unresolved,
                    "join_ready": join_ready,
                    "ambiguous_queue": len(join_questions),
                    "gate1_questions": q_count,
                }, default=str),
                discovery_summary_json=json.dumps(stage2_outputs["discovery_summary"], default=str),
                blocking_reason=(
                    "AMBIGUOUS_JOINS" if (remaining_unresolved > 0 and q_count == 0) else None
                ),
                last_progress_at=utcnow(),
            )
        )
        try:
            from knowledge_base.governance.readiness_service import persist_connection_readiness
            from knowledge_base.governance.readiness_service import ConnectionReadiness
            await persist_connection_readiness(
                db,
                company_code=company_code,
                connection_id=connection_id,
                readiness=ConnectionReadiness(
                    schema_ready=False,
                    analytics_ready=False,
                    join_ready=join_ready,
                    vector_ready=False,
                    nlsql_ready=False,
                    blocking_reasons=([] if join_ready else ["AMBIGUOUS_JOINS"]),
                    details={
                        "unresolved_ambiguous_joins": remaining_unresolved,
                        "gate1_questions": q_count,
                        "phase": "segment_a",
                    },
                ),
                unresolved_ambiguous_joins=remaining_unresolved,
            )
        except Exception:
            logger.debug("[SEGMENT A] readiness persist skipped", exc_info=True)
        logger.info(
            "[STAGE2] readiness passed run_id=%s output_counts=%s next_state=%s",
            run_id,
            stage2_outputs["counts"],
            WorkflowState.JOIN_CLARIFICATION.value if q_count > 0 else WorkflowState.SEGMENT_B1_RUNNING.value,
        )

        # 6. Update KBPipelineRun state via run_service
        target_state = WorkflowState.JOIN_CLARIFICATION if q_count > 0 else WorkflowState.SEGMENT_B1_RUNNING
        transitioned = await run_service.transition(
            db,
            run_id=run_id,
            company_code=company_code,
            connection_id=connection_id,
            expected=WorkflowState.SEGMENT_A_EXECUTING,
            target=target_state,
            current_gate="join_clarification" if q_count > 0 else None,
            current_round=1 if q_count > 0 else 0,
            clear_gate=q_count == 0,
        )
        if not transitioned:
            await db.rollback()
            logger.info(
                "[SEGMENT A] Completion transition stale for run_id=%s; rolling back worker changes",
                run_id,
            )
            return SegmentResult(
                status="stale",
                next_gate=None,
                gate_has_items=False,
                sse_events_emitted=0,
                error=None,
            )

        gate_has_items = (q_count > 0)

        # Update artifact
        artifact = await _get_or_create_pipeline_artifact(
            db,
            company_code=company_code,
            connection_id=connection_id,
        )

        artifact.run_id = run_id
        artifact.pipeline_status = "waiting_for_input" if gate_has_items else "success"
        artifact.current_gate = "join_clarification" if gate_has_items else None
        artifact.updated_at = utcnow()

        if gate_has_items:
            from knowledge_base.governance.hitl_display_rewrite import mark_hitl_display_pending

            run_row = await run_service.load_scoped_run(
                db,
                run_id=run_id,
                company_code=company_code,
                connection_id=connection_id,
            )
            await mark_hitl_display_pending(
                db,
                run=run_row,
                gate=Gate.JOIN_CLARIFICATION.value,
                question_count=q_count,
            )

        await db.commit()

        if gate_has_items:
            from knowledge_base.governance.hitl_display_rewrite import enqueue_hitl_display_rewrite

            await enqueue_hitl_display_rewrite(run_id, Gate.JOIN_CLARIFICATION.value)

        sse_emitted = int(await _emit_progress_event(progress_callback, {
            "event": "hitl_required" if gate_has_items else "segment_a_complete",
            "gate": "join_clarification" if gate_has_items else None,
            "run_id": run_id,
            "gate_has_items": gate_has_items,
        }))

        logger.info(
            "[SEGMENT A] Segment A complete for run_id=%s. Staged entities and queue. gate_has_items=%s",
            run_id, gate_has_items
        )

        # ── Narrative log: Segment A COMPLETE ────────────────────────────────
        try:
            if rl_a:
                rl_a.section("SEGMENT A COMPLETE")
                rl_a.stat("Status", "waiting_for_input (Gate 1 open)" if gate_has_items else "completed")
                rl_a.stat("Next phase", "JOIN_CLARIFICATION" if gate_has_items else "SEGMENT_B1_RUNNING")
        except Exception as _le:
            logger.debug("[KBRunLog] Segment A complete log error: %s", _le)

        return SegmentResult(
            status="waiting_for_input" if gate_has_items else "completed",
            next_gate="join_clarification" if gate_has_items else None,
            gate_has_items=gate_has_items,
            sse_events_emitted=sse_emitted,
        )


async def run_segment_b1(
    run_id: str,
    company_code: str,
    connection_id: int,
    user_id: int,
    plan: Optional[RunPlan] = None,
    ddl: str = "",
    sop: str = "",
    doc_context: Any = None,
    progress_callback: Any = None,
    **kwargs: Any,
) -> SegmentResult:
    """
    Segment B1: Governed Proposal Generation & Expression Validation.
    Loads B1 context (DDL, accepted relationships, claims, column profiles),
    runs semantic proposal agents 4-10, 12, validates metric expressions,
    stages rule proposals, populates Gate 2 queue, and transitions run state.
    """
    from knowledge_base.orchestrator.langgraph_pipeline import build_segment_b1_pipeline
    from knowledge_base.governance import (
        run_service,
        staging_service,
        claim_service,
        question_service,
    )
    from knowledge_base.governance.claim_service import SEMANTIC_CLAIM_TYPES
    from knowledge_base.governance.expression_validator import (
        validate_metric_expression,
        ExpressionValidationStatus,
        ExpressionValidation,
    )
    from knowledge_base.governance.metric_contract import (
        autofill_metric_contract_fields,
        gate2_metric_finding_codes,
        metric_definition_values,
        validate_metric_contract,
    )
    from knowledge_base.governance.schema_catalog import SchemaCatalog
    from knowledge_base.governance.constants import WorkflowState, GovernanceState, ApprovalStatus, Gate
    from knowledge_base.governance.utils import generate_rule_key, safe_json_dumps, safe_json_loads
    from knowledge_base.governance.rule_field_mapping import extract_rule_column_fields, rule_key_scope
    from models import KBKnowledgeRule

    logger.info(
        "[SEGMENT B1] Starting Segment B1 execution run_id=%s company=%s connection_id=%s",
        run_id, company_code, connection_id
    )

    # ── Narrative log: Segment B1 START ──────────────────────────────────────
    try:
        rl_b1 = get_existing_kb_run_log(run_id) or get_kb_run_log(
            run_id=run_id, company_code=company_code, connection_id=connection_id
        )
        rl_b1.section("SEGMENT B1 — SEMANTIC PROPOSAL AGENTS")
        rl_b1.info("Agents: table_recommendations → [agent4..agent9 parallel] → agent10 (KPIs) → agent12 (validation)")
    except Exception as _le:
        logger.debug("[KBRunLog] Segment B1 start log error: %s", _le)
        rl_b1 = None

    async with db_manager.SessionLocal() as db:
        resolved_ddl, resolved_sop = await _resolve_ddl_and_sop(
            db, company_code, connection_id, user_id, plan, ddl_input=ddl, sop_input=sop
        )

        try:
            # 1. Load B1 Context
            run = await run_service.load_scoped_run(
                db, run_id=run_id, company_code=company_code, connection_id=connection_id
            )
            catalog_source = kwargs.get("schema_snapshot") or (run.schema_snapshot_json if run and run.schema_snapshot_json else None) or (plan.snapshot if plan else None)
            catalog = SchemaCatalog.from_snapshot(safe_json_loads(catalog_source, default={}) or {})

            relationships = await staging_service.list_b1_relationships(
                db, company_code=company_code, connection_id=connection_id, run_id=run_id
            )

            # 1B. Extract and persist semantic document claims if SOP is present
            if resolved_sop and resolved_sop.strip():
                try:
                    import hashlib
                    from knowledge_base.doc_context_extractor import (
                        extract_semantic_claims_from_documents,
                        prepare_semantic_claims_for_persistence,
                    )
                    from services.llm_provider import get_llm
                    llm = get_llm()
                    table_names = set(catalog.tables.keys())
                    doc_claims_res = await extract_semantic_claims_from_documents(resolved_sop, table_names, llm)
                    doc_hash = hashlib.sha256(resolved_sop.encode("utf-8")).hexdigest()[:16]
                    persisted_dicts = prepare_semantic_claims_for_persistence(
                        doc_claims_res,
                        company_code=company_code,
                        connection_id=connection_id,
                        run_id=run_id,
                        doc_hash=doc_hash,
                        source_locator={"document": "sop_content", "chunk": 0},
                    )
                    if persisted_dicts:
                        await claim_service.upsert_claims(db, persisted_dicts)
                        await db.commit()
                        if await run_service.check_cancellation_requested(
                            db,
                            run_id=run_id,
                            company_code=company_code,
                            connection_id=connection_id,
                        ):
                            return SegmentResult(
                                status="cancelled",
                                next_gate=None,
                                gate_has_items=False,
                                sse_events_emitted=0,
                                error="Cancellation requested after Segment B1 mid-persist claims",
                            )
                except Exception as e:
                    logger.warning("[SEGMENT B1] Document claim extraction warning: %s", e)

            claims = await claim_service.list_run_claims(
                db, company_code=company_code, connection_id=connection_id, run_id=run_id, claim_types=SEMANTIC_CLAIM_TYPES
            )
            profiles = await staging_service.list_safe_profiles(
                db, company_code=company_code, connection_id=connection_id, run_id=run_id
            )

            # Stage 4 starts only after Gate 1. Regenerate table/column business
            # meanings here so pre-Gate-1 Agent 1/2 prose can never become truth.
            from knowledge_base.governance.business_meaning_service import (
                propose_and_stage_business_meanings,
            )

            staged_entities = await staging_service.list_staged_entities(
                db, company_code=company_code, connection_id=connection_id, run_id=run_id
            )
            stage4_summary = await propose_and_stage_business_meanings(
                db,
                entities=staged_entities,
                relationships=relationships,
                claims=claims,
                llm=kwargs.get("business_meaning_llm"),
            )
            await db.commit()
            logger.info(
                "[STAGE 4] Business meanings staged run_id=%s entities=%d ai_proposals=%d "
                "verified_sources=%d hypotheses=%d",
                run_id,
                stage4_summary["entities"],
                stage4_summary["ai_proposals"],
                stage4_summary["verified_sources"],
                stage4_summary["hypotheses"],
            )
            if rl_b1:
                rl_b1.banner("Stage 4 Business Meaning Proposals")
                rl_b1.stat("Table/column meanings staged", stage4_summary["entities"])
                rl_b1.stat("Post-Gate-1 AI proposals", stage4_summary["ai_proposals"])
                rl_b1.stat("Verified source descriptions", stage4_summary["verified_sources"])
                rl_b1.stat("Explicit hypotheses", stage4_summary["hypotheses"])
                log_field_samples(
                    run_id=run_id,
                    kind="stage4.entity",
                    records=[{
                        "record_key": entity.record_key,
                        "technical_description": entity.technical_description,
                        "source_description": entity.source_description,
                        "ai_proposed_description": entity.ai_proposed_description,
                        "business_description": entity.business_description,
                        "approved_description": entity.approved_description,
                        "description_source": entity.description_source,
                        "description_confidence": entity.description_confidence,
                        "approval_status": entity.approval_status,
                        "approved_by": entity.approved_by,
                        "approved_at": entity.approved_at,
                        "version": entity.version,
                        "evidence_ids": safe_json_loads(entity.evidence_ids_json, default=[]),
                    } for entity in staged_entities],
                    fields=[
                        "technical_description", "source_description",
                        "ai_proposed_description", "business_description",
                        "approved_description", "description_source",
                        "description_confidence", "approval_status", "approved_by",
                        "approved_at", "version", "evidence_ids",
                    ],
                    name_key="record_key",
                    run_log=rl_b1,
                )

            # 2. Build and invoke Segment B1 LangGraph pipeline
            pipeline_b1 = build_segment_b1_pipeline()

            from services.agent_connection_utils import build_db_executor
            db_executor = await build_db_executor(
                db=db,
                connection_id=connection_id,
                db_executor_override=kwargs.get("db_executor") or kwargs.get("db_engine"),
            )

            from knowledge_base.governance.pipeline_cache_service import (
                prune_relationship_context_for_b1,
            )

            rel_dicts = []
            for r in relationships:
                parsed_ev = safe_json_loads(r.evidence_json) if r.evidence_json else None
                if isinstance(parsed_ev, dict) and parsed_ev:
                    item = dict(parsed_ev)
                    item["left_table"] = r.left_table
                    item["left_column"] = r.left_column
                    item["right_table"] = r.right_table
                    item["right_column"] = r.right_column
                    if r.join_sql:
                        item["join_sql"] = r.join_sql
                    if r.relationship_type:
                        item["relationship_type"] = r.relationship_type
                    if r.record_key:
                        item["record_key"] = r.record_key
                    rel_dicts.append(item)
                else:
                    rel_dicts.append({
                        "left_table": r.left_table,
                        "left_column": r.left_column,
                        "right_table": r.right_table,
                        "right_column": r.right_column,
                        "join_sql": r.join_sql,
                        "relationship_type": r.relationship_type,
                        "record_key": r.record_key,
                    })

            rel_pruned, rel_full = prune_relationship_context_for_b1(rel_dicts)
            if len(rel_pruned) < len(rel_full):
                logger.info(
                    "[SEGMENT B1] Pruned relationship context for agents run_id=%s edges=%d full=%d",
                    run_id,
                    len(rel_pruned),
                    len(rel_full),
                )

            from knowledge_base.governance.dependency_graph import load_dependency_graph
            dep_graph = await load_dependency_graph(
                db, company_code=company_code, connection_id=connection_id, run_id=run_id
            )

            covered = set()
            for r in rel_full:
                if r.get("left_table"):
                    covered.add(str(r["left_table"]).lower())
                if r.get("right_table"):
                    covered.add(str(r["right_table"]).lower())

            all_tables = set(catalog.tables.keys())
            orphan_tables = [t for t in sorted(all_tables) if t.lower() not in covered]
            coverage_report = {
                "total_tables": len(all_tables),
                "tables_with_relations": len(covered),
                "orphan_tables": orphan_tables,
                "orphan_count": len(orphan_tables),
                "coverage_pct": round(100 * len(covered) / len(all_tables), 1) if all_tables else 0.0,
            }

            claim_dicts = []
            for c in claims:
                parsed_norm = safe_json_loads(c.normalized_json) if c.normalized_json else None
                if isinstance(parsed_norm, dict) and parsed_norm:
                    c_dict = dict(parsed_norm)
                    c_dict.setdefault("claim_id", c.claim_id)
                    c_dict.setdefault("claim_type", c.claim_type)
                    c_dict.setdefault("claim_text", c.claim_text)
                    c_dict.setdefault("source_excerpt", c.source_excerpt)
                    claim_dicts.append(c_dict)
                else:
                    claim_dicts.append({
                        "claim_id": c.claim_id,
                        "claim_type": c.claim_type,
                        "claim_text": c.claim_text,
                        "source_excerpt": c.source_excerpt,
                    })
            cat_profiles = {p["column"]: p.get("categorical_values") for p in profiles if isinstance(p, dict) and "column" in p}

            cols_list = []
            tables_list = []
            for t_name, t_obj in catalog.tables.items():
                table_name = str(getattr(t_obj, "name", None) or t_name)
                table_columns = []
                for c_name, c_obj in t_obj.columns.items():
                    column_name = str(getattr(c_obj, "name", None) or c_name)
                    data_type = str(getattr(c_obj, "data_type", "TEXT") or "TEXT")
                    table_columns.append({
                        "name": column_name,
                        "type": data_type,
                    })
                    cols_list.append({
                        "table": table_name,
                        "column": column_name,
                        "column_id": f"{table_name}.{column_name}",
                        "datatype": data_type,
                    })
                tables_list.append({
                    "table_name": table_name,
                    "columns": table_columns,
                })

            has_sop = bool(resolved_sop and resolved_sop.strip())
            capabilitymap = {
                "has_sop": has_sop,
                "ddl_valid": True,
                # SOP enriches agents; never skip semantic agents when schema exists.
                "trigger_decisions": {
                    "run_agent4_constraints": True,
                    "run_agent5_metrics": True,
                    "run_agent6_derived_logic": True,
                    "run_agent7_business_rules": True,
                    "run_agent10_kpis": True,
                    "run_schema_metric_inference": not has_sop,
                }
            }

            # Table recommendations need ORM objects (ids alone are not enough).
            orm_user = await db.get(User, user_id)
            orm_connection = await db.get(Connection, connection_id)
            if not orm_user or not orm_connection:
                logger.warning(
                    "[SEGMENT B1] Missing ORM for table recs run_id=%s user_id=%s "
                    "connection_id=%s user_found=%s connection_found=%s",
                    run_id, user_id, connection_id, bool(orm_user), bool(orm_connection),
                )

            initial_state = {
                "ddl": resolved_ddl,
                "sop": resolved_sop,
                "doc_context": doc_context,
                "company_code": company_code,
                "connection_id": connection_id,
                "user_id": user_id,
                "user": orm_user,
                "connection": orm_connection,
                "run_id": run_id,
                "plan": plan,
                "db": db,
                "db_engine": db_executor,
                "dialect": (
                    getattr(plan, "db_type", None)
                    or getattr(plan, "dialect", None)
                    or getattr(catalog, "dialect", None)
                    or "mysql"
                ),
                "catalog": catalog,
                "tables": tables_list,
                "parsed_tables": tables_list,
                "columns": cols_list,
                "capabilitymap": capabilitymap,
                "relationships": rel_pruned,
                "relationships_all": rel_full,
                "schema_fingerprint": getattr(plan, "schema_fingerprint", "") or "",
                "kb_pipeline_cache_enabled": True,
                "dependency_graph": dep_graph,
                "coverage_report": coverage_report,
                "orphan_tables": orphan_tables,
                "claims": claim_dicts,
                "categorical_profiles": cat_profiles,
                "_progress_callback": progress_callback,
                "sop_doc_hashes": plan.new_doc_hashes if plan else {},
                "constraints": [],
                "metrics": [],
                "derivedlogic": [],
                "businessrules": [],
                "rolemappings": [],
                "flows": [],
                "kpis": [],
                "_agent_timings": {},
            }

            state = await pipeline_b1.ainvoke(initial_state)

            # Measure-column classification always; metric backup only if Agent 5 empty.
            schema_inferred_keys: set = set()
            try:
                from knowledge_base.governance.measure_columns import (
                    classify_measure_columns_lite,
                    stamp_measure_kind,
                )
                from knowledge_base.agents.schema_metric_inference import (
                    ensure_schema_count_metrics,
                    infer_schema_metrics,
                )
                from knowledge_base.governance.utils import safe_json_dumps, safe_json_loads

                classified = await classify_measure_columns_lite(cols_list)
                col_ents = (
                    await db.execute(
                        select(KBKnowledgeEntity).where(
                            KBKnowledgeEntity.company_code == company_code,
                            KBKnowledgeEntity.connection_id == connection_id,
                            KBKnowledgeEntity.run_id == run_id,
                            KBKnowledgeEntity.entity_type == "column",
                        )
                    )
                ).scalars().all()
                stamped = 0
                for ent in col_ents:
                    key = (
                        str(ent.table_name or "").lower(),
                        str(ent.column_name or "").lower(),
                    )
                    meta = classified.get(key)
                    if not meta:
                        continue
                    kind = str(meta.get("kind") or "none")
                    if kind == "none":
                        continue
                    evidence = safe_json_loads(ent.evidence_json, default={}) or {}
                    if not isinstance(evidence, dict):
                        evidence = {}
                    ent.evidence_json = safe_json_dumps(
                        stamp_measure_kind(
                            evidence,
                            kind=kind,
                            reason=str(meta.get("reason") or ""),
                        )
                    )
                    # A Lite-model classification is useful physical-schema
                    # evidence, but it is not a business metric definition.
                    # Keep it as an AI proposal for the compact final-review
                    # draft; only a reviewed metric can carry business meaning
                    # such as revenue, cost, or bookings.
                    ent.governance_state = GovernanceState.PENDING_APPROVAL.value
                    ent.approval_status = ApprovalStatus.PENDING_REVIEW.value
                    stamped += 1

                # ---- Statistical fingerprints (Phase 2) ---------------------------
                # MetaKB-only enrichment: read pre-computed fingerprints from the
                # app catalog (metakb_fields.fingerprint_json) and stamp them into
                # column entity structureddata for publication / rich-DDL formatting.
                # No live user-warehouse sampling here. Failures are non-fatal.
                if col_ents:
                    try:
                        from services.fingerprinter import compute_column_fingerprints

                        col_specs = [
                            {
                                "table": ent.table_name,
                                "column": ent.column_name,
                                "datatype": getattr(ent, "data_type", None) or "TEXT",
                            }
                            for ent in col_ents
                        ]
                        fingerprints = await compute_column_fingerprints(
                            db,
                            col_specs,
                            company_code=company_code,
                            connection_id=connection_id,
                            stamp=False,
                        )
                        fingerprint_stamped = 0
                        for ent in col_ents:
                            fp_key = (
                                str(ent.table_name or "").casefold(),
                                str(ent.column_name or "").casefold(),
                            )
                            fp = fingerprints.get(fp_key)
                            if not fp:
                                continue
                            evidence = safe_json_loads(ent.evidence_json, default={}) or {}
                            if not isinstance(evidence, dict):
                                evidence = {}
                            sd = evidence.get("structureddata")
                            if not isinstance(sd, dict):
                                sd = {}
                            sd["fingerprint"] = fp
                            evidence["structureddata"] = sd
                            ent.evidence_json = safe_json_dumps(evidence)
                            fingerprint_stamped += 1
                        logger.info(
                            "[SEGMENT B1] metakb fingerprint stamped for %d/%d column entities "
                            "run_id=%s connection_id=%s company_code=%s",
                            fingerprint_stamped,
                            len(col_ents),
                            run_id,
                            connection_id,
                            company_code,
                        )
                        if rl_b1:
                            rl_b1.stat(
                                "MetaKB fingerprint columns stamped",
                                fingerprint_stamped,
                            )
                    except Exception as _fp_exc:  # noqa: BLE001 — enrichment is optional
                        logger.warning(
                            "[SEGMENT B1] fingerprint stamping failed (non-fatal): %s",
                            _fp_exc,
                        )
                existing = list(state.get("metrics") or [])
                inferred: list = []
                if not existing:
                    inferred = await infer_schema_metrics(cols_list, classified=classified)
                # Agent outputs and LLM schema inference are both best-effort.
                # Every discovered table still needs a safe analytical starting
                # point, so add a dialect-agnostic COUNT(*) baseline for tables
                # not covered by either source.  This is schema-derived rather
                # than a table-name/product-specific fallback.
                baseline_metrics = ensure_schema_count_metrics(
                    cols_list,
                    existing_metrics=existing + inferred,
                )
                state["metrics"] = existing + inferred + baseline_metrics
                for m in inferred + baseline_metrics:
                    if isinstance(m, dict):
                        schema_inferred_keys.add(
                            str(m.get("metric_name") or "").strip().lower()
                        )
                if rl_b1:
                    rl_b1.banner("Schema measure enrichment")
                    rl_b1.stat("Lite-classified measure columns stamped", stamped)
                    rl_b1.stat("Agent5 metrics before backup", len(existing))
                    rl_b1.stat("Full-LLM backup inferred metrics", len(inferred))
                    rl_b1.stat("Schema row-count baseline metrics", len(baseline_metrics))
                logger.info(
                    "[SEGMENT B1] schema enrichment run_id=%s stamped_cols=%d "
                    "agent5_metrics=%d backup_inferred=%d baseline_metrics=%d has_sop=%s",
                    run_id, stamped, len(existing), len(inferred), len(baseline_metrics), has_sop,
                )
            except Exception:
                logger.exception(
                    "[SEGMENT B1] schema measure enrichment failed run_id=%s",
                    run_id,
                )

            if await run_service.check_cancellation_requested(
                db,
                run_id=run_id,
                company_code=company_code,
                connection_id=connection_id,
            ):
                await db.rollback()
                return SegmentResult(
                    status="cancelled",
                    next_gate=None,
                    gate_has_items=False,
                    sse_events_emitted=0,
                    error="Cancellation requested after Segment B1 ainvoke",
                )

            # ── Narrative log: B1 agent results ──────────────────────────────
            try:
                if rl_b1:
                    rl_b1.banner("LangGraph Pipeline Complete — Agent Output Counts")
                    rl_b1.stat("Relationships loaded into B1 (accepted)", len(relationships))
                    rl_b1.stat("Tables in catalog", len(list(catalog.tables.keys())))
                    rl_b1.stat("Columns in catalog", len(cols_list))
                    has_sop_str = "yes" if (resolved_sop and resolved_sop.strip()) else "no"
                    rl_b1.stat("SOP/business context present", has_sop_str)
                    rl_b1.blank()
                    rl_b1.info("Agent outputs:")
                    cap = state.get("capabilitymap") or {}
                    triggers = cap.get("trigger_decisions") or {}
                    has_sop_flag = bool(resolved_sop and resolved_sop.strip())

                    def _outcome(trigger_key: str, count: int, *, upstream_ok: bool = True) -> str:
                        if not triggers.get(trigger_key, False):
                            return "skipped_not_triggered"
                        if not upstream_ok:
                            return "skipped_no_upstream"
                        if count == 0:
                            return "ran_zero" if has_sop_flag else "ran_zero_schema_only"
                        return f"ran_{count}" + ("" if has_sop_flag else "_schema_only")

                    n_constraints = len(state.get("constraints") or [])
                    n_metrics = len(state.get("metrics") or [])
                    n_derived = len(state.get("derivedlogic") or [])
                    n_rules = len((state.get("businessrules") or []) + (state.get("business_rules") or []))
                    n_roles = len(state.get("rolemappings") or [])
                    n_flows = len(state.get("flows") or [])
                    n_kpis = len(state.get("kpis") or [])
                    n_issues = len(state.get("issueslog") or [])
                    llm_summary = state.get("llm_validation_summary")

                    rl_b1.stat("  agent4  — constraints", f"{n_constraints} ({_outcome('run_agent4_constraints', n_constraints)})")
                    rl_b1.stat("  agent5  — metrics", f"{n_metrics} ({_outcome('run_agent5_metrics', n_metrics)})")
                    rl_b1.stat("  agent6  — derived logic", f"{n_derived} ({_outcome('run_agent6_derived_logic', n_derived)})")
                    rl_b1.stat("  agent7  — business rules", f"{n_rules} ({_outcome('run_agent7_business_rules', n_rules)})")
                    rl_b1.stat("  agent8  — role mappings", f"{n_roles} (ran_{n_roles})" if n_roles else f"0 (ran_zero)")
                    rl_b1.stat("  agent9  — flows", f"{n_flows} (ran_{n_flows})" if n_flows else f"0 (ran_zero)")
                    rl_b1.stat(
                        "  agent10 — KPIs",
                        f"{n_kpis} ({_outcome('run_agent10_kpis', n_kpis, upstream_ok=bool(n_metrics or n_derived))})",
                    )
                    rl_b1.stat("  agent12 — issues logged", n_issues)
                    if llm_summary:
                        rl_b1.stat("  agent12 — llm validation summary", str(llm_summary)[:240])
                    elif n_issues == 0:
                        rl_b1.ok("Agent 12: schema validation passed (no issues logged)")
                    rl_b1.blank()
                    rl_b1.stat("Orphaned tables (no joins)", len(orphan_tables))
                    if orphan_tables:
                        rl_b1.record_list("Orphan tables", sorted(orphan_tables), max_shown=20)
            except Exception as _le:
                logger.debug("[KBRunLog] Segment B1 agent output log error: %s", _le)

            # 3. Validate and Stage Proposals
            accepted_tables = set(catalog.tables.keys())
            for r in relationships:
                if r.left_table:
                    accepted_tables.add(r.left_table)
                if r.right_table:
                    accepted_tables.add(r.right_table)

            # C1: Cap schema-only invent so no-docs runs don't flood review with junk.
            if not has_sop:
                from knowledge_base.governance.answer_normalizer import looks_like_sql_formula

                def _cap_by_confidence(items: List[Any], limit: int) -> List[Any]:
                    dicts = [i for i in items if isinstance(i, dict)]
                    other = [i for i in items if not isinstance(i, dict)]
                    dicts.sort(
                        key=lambda x: float(x.get("confidence") or x.get("score") or 0.0),
                        reverse=True,
                    )
                    return dicts[:limit] + other

                n_tables = max(1, len(list(catalog.tables.keys())))
                kpi_cap = max(8, n_tables * 3)
                constraint_cap = max(12, n_tables * 4)
                metric_cap = max(10, n_tables * 3)
                before = {
                    "kpis": len(state.get("kpis") or []),
                    "constraints": len(state.get("constraints") or []),
                    "metrics": len(state.get("metrics") or []),
                }
                state["kpis"] = _cap_by_confidence(list(state.get("kpis") or []), kpi_cap)
                state["constraints"] = _cap_by_confidence(
                    list(state.get("constraints") or []), constraint_cap
                )
                # Prefer metrics that already look like real SQL formulas.
                metrics_list = [m for m in (state.get("metrics") or []) if isinstance(m, dict)]
                sqlish = []
                non_sql = []
                for m in metrics_list:
                    mapped = extract_rule_column_fields(
                        m, rule_type="metric", fallback_name="unnamed_metric"
                    )
                    if looks_like_sql_formula(mapped.get("formula_sql") or ""):
                        sqlish.append(m)
                    else:
                        non_sql.append(m)
                sqlish = _cap_by_confidence(sqlish, metric_cap)
                remaining = max(0, metric_cap - len(sqlish))
                state["metrics"] = sqlish + _cap_by_confidence(non_sql, remaining)
                logger.info(
                    "[SEGMENT B1] schema-only invent caps run_id=%s before=%s "
                    "after_kpis=%d after_constraints=%d after_metrics=%d",
                    run_id,
                    before,
                    len(state.get("kpis") or []),
                    len(state.get("constraints") or []),
                    len(state.get("metrics") or []),
                )

            # 3. Bulk Stage All Rule Proposals
            # Collect all proposals into a single list, then bulk upsert once
            # (vs 1,280 individual upsert_rule_proposal calls — the #1 B1 time sink)
            all_rule_proposals: List[Dict[str, Any]] = []

            def _proposal_from_agent(
                record: Dict[str, Any],
                rule_type: str,
                *,
                record_key: str,
                fallback_name: str,
                extra: Optional[Dict[str, Any]] = None,
            ) -> Dict[str, Any]:
                mapped = extract_rule_column_fields(
                    record, rule_type=rule_type, fallback_name=fallback_name
                )
                proposal: Dict[str, Any] = {
                    "record_key": record_key,
                    "rule_type": rule_type,
                    "rule_name": mapped["rule_name"],
                    "target_table": mapped["target_table"],
                    "target_column": mapped["target_column"],
                    "description": mapped["description"],
                    "business_context": mapped["business_context"],
                    "formula_sql": mapped["formula_sql"],
                    "aggregation": mapped["aggregation"],
                    "null_handling": mapped["null_handling"],
                    "governance_state": GovernanceState.PENDING_APPROVAL.value,
                    "approval_status": ApprovalStatus.PENDING_REVIEW.value,
                    "source_claim_ids": mapped["source_claim_ids"] or record.get("source_claim_ids"),
                    "evidence_json": record,
                }
                if extra:
                    proposal.update(extra)
                return proposal

            # Temporary: metric validation results keyed by record_key
            metric_validations: Dict[str, Tuple[Dict[str, Any], ExpressionValidation]] = {}

            # 3a. Process Metrics
            from knowledge_base.governance.answer_normalizer import looks_like_sql_formula

            for m in (state.get("metrics") or []):
                if not isinstance(m, dict):
                    continue
                mapped = extract_rule_column_fields(m, rule_type="metric", fallback_name="unnamed_metric")
                m_name = mapped["rule_name"]
                t_table = mapped["target_table"]
                t_col = mapped["target_column"]
                f_sql = mapped["formula_sql"] or ""

                rec_key = generate_rule_key("metric", m_name, target_table=t_table, target_column=t_col)
                if f_sql and not looks_like_sql_formula(f_sql):
                    val_res = ExpressionValidation(
                        status=ExpressionValidationStatus.INVALID,
                        errors=[
                            "formula_sql is not a SQL expression "
                            f"(got English/label text: {f_sql[:80]!r})"
                        ],
                        finding_codes=["invalid_parse", "non_sql_formula"],
                    )
                else:
                    val_res = validate_metric_expression(
                        f_sql,
                        catalog=catalog,
                        accepted_tables=accepted_tables,
                        target_table=t_table,
                        dialect=catalog.dialect if hasattr(catalog, "dialect") else "mysql",
                    )

                metric_fields = metric_definition_values(m)
                # Fill soft metadata before contract check — Gate 2 is not a form quiz.
                autofill_metric_contract_fields(m)
                metric_fields = metric_definition_values(m)
                contract_result = validate_metric_contract(m)
                if not contract_result.complete:
                    # Park incompleteness for owner review — do not invent checklist HITL.
                    val_res = ExpressionValidation(
                        status=val_res.status
                        if val_res.status in (
                            ExpressionValidationStatus.VALID,
                            ExpressionValidationStatus.VALID_WITH_WARNING,
                        )
                        else ExpressionValidationStatus.INVALID,
                        errors=list(val_res.errors or []) + [
                            "Metric parked for owner review; unresolved after autofill: "
                            + ", ".join(contract_result.missing_fields)
                        ],
                        finding_codes=list(val_res.finding_codes or []),
                        dependency_keys=val_res.dependency_keys,
                        bindings=val_res.bindings,
                        warnings=val_res.warnings,
                        ast_repr=val_res.ast_repr,
                    )

                expr_ok = val_res.status in (
                    ExpressionValidationStatus.VALID,
                    ExpressionValidationStatus.VALID_WITH_WARNING,
                )
                if expr_ok and contract_result.complete:
                    gov_state = GovernanceState.PENDING_APPROVAL.value
                elif expr_ok and not contract_result.complete:
                    gov_state = GovernanceState.PENDING_REVIEW_MANUAL.value
                elif gate2_metric_finding_codes(val_res.finding_codes):
                    gov_state = GovernanceState.PENDING_CLARIFICATION.value
                else:
                    gov_state = GovernanceState.PENDING_REVIEW_MANUAL.value
                approval_status = ApprovalStatus.PENDING_REVIEW.value
                # SQL validation proves a proposed calculation can execute; it
                # does not prove that SUM(amount) means revenue for this
                # organization.  Only the deterministic physical-row COUNT(*)
                # baseline is safe to auto-approve.  LLM schema inference stays
                # in the proposed knowledge draft for business-owner review.
                is_schema_inferred = (
                    str(m.get("inference_source") or "").startswith("schema_only")
                    or str(m.get("definition_owner") or "") == "schema_inference"
                    or str(m.get("metric_name") or "").strip().lower() in schema_inferred_keys
                )
                is_schema_baseline_count = (
                    str(m.get("inference_source") or "") == "schema_baseline_count"
                )
                if (
                    is_schema_baseline_count
                    and expr_ok
                    and contract_result.complete
                    and looks_like_sql_formula(f_sql)
                ):
                    gov_state = GovernanceState.APPROVED.value
                    approval_status = ApprovalStatus.APPROVED.value
                elif is_schema_inferred and not expr_ok:
                    # Weak schema invent → Gate2 clarification, not silent approve.
                    gov_state = GovernanceState.PENDING_CLARIFICATION.value
                    approval_status = ApprovalStatus.PENDING_REVIEW.value

                all_rule_proposals.append(_proposal_from_agent(
                    m,
                    "metric",
                    record_key=rec_key,
                    fallback_name="unnamed_metric",
                    extra={
                        "governance_state": gov_state,
                        "approval_status": approval_status,
                        "validation_json": val_res.model_dump(),
                        "dependency_keys_json": val_res.dependency_keys,
                        "synonyms": metric_fields["synonyms"],
                        "base_entity": metric_fields["base_entity"],
                        "entity_grain": metric_fields["entity_grain"],
                        "valid_dimensions": metric_fields["valid_dimensions"],
                        "default_filters": metric_fields["default_filters"],
                        "exclusions": metric_fields["exclusions"],
                        "time_field": metric_fields["time_field"],
                        "time_basis": metric_fields["time_basis"],
                        "currency": metric_fields["currency"],
                        "unit": metric_fields["unit"],
                        "duplicate_handling": metric_fields["duplicate_handling"],
                        "definition_owner": metric_fields["definition_owner"],
                        "validation_cases": metric_fields["validation_cases"],
                    },
                ))
                metric_validations[rec_key] = (m, val_res)

            logger.info(
                "[SEGMENT B1][STAGE5] Metric definitions evaluated run_id=%s total=%d business_clarification_required=%d",
                run_id,
                len(metric_validations),
                sum(
                    1
                    for _, validation in metric_validations.values()
                    if any(code.startswith("metric_") and code.endswith("_unresolved") for code in validation.finding_codes)
                ),
            )

            # 3b. Process KPIs
            for k in (state.get("kpis") or []):
                if not isinstance(k, dict):
                    continue
                mapped = extract_rule_column_fields(k, rule_type="kpi_target", fallback_name="unnamed_kpi")
                rec_key = generate_rule_key(
                    "kpi_target",
                    mapped["rule_name"],
                    target_table=mapped["target_table"],
                    target_column=mapped["target_column"],
                )
                f_sql = mapped["formula_sql"] or ""
                kpi_extra: Dict[str, Any] = {}
                if f_sql and not looks_like_sql_formula(f_sql):
                    kpi_extra = {
                        "formula_sql": None,
                        "governance_state": GovernanceState.PENDING_CLARIFICATION.value,
                        "approval_status": ApprovalStatus.PENDING_REVIEW.value,
                        "validation_json": {
                            "status": ExpressionValidationStatus.INVALID.value,
                            "errors": [
                                "KPI formula_sql is not SQL "
                                f"(got English/label text: {f_sql[:80]!r})"
                            ],
                            "finding_codes": ["invalid_parse", "non_sql_formula"],
                        },
                    }
                elif f_sql:
                    kpi_val = validate_metric_expression(
                        f_sql,
                        catalog=catalog,
                        accepted_tables=accepted_tables,
                        target_table=mapped["target_table"],
                        dialect=catalog.dialect if hasattr(catalog, "dialect") else "mysql",
                    )
                    if kpi_val.status not in (
                        ExpressionValidationStatus.VALID,
                        ExpressionValidationStatus.VALID_WITH_WARNING,
                    ):
                        kpi_extra = {
                            "governance_state": GovernanceState.PENDING_CLARIFICATION.value,
                            "approval_status": ApprovalStatus.PENDING_REVIEW.value,
                            "validation_json": kpi_val.model_dump(),
                        }
                all_rule_proposals.append(_proposal_from_agent(
                    k,
                    "kpi_target",
                    record_key=rec_key,
                    fallback_name="unnamed_kpi",
                    extra=kpi_extra or None,
                ))

            # 3c. Process Business Rules
            br_items = (state.get("businessrules") or []) + (state.get("business_rules") or [])
            for br in br_items:
                if not isinstance(br, dict):
                    continue
                mapped = extract_rule_column_fields(br, rule_type="business_rule", fallback_name="unnamed_rule")
                rec_key = generate_rule_key(
                    "business_rule",
                    mapped["rule_name"],
                    target_table=mapped["target_table"],
                    target_column=mapped["target_column"],
                )
                all_rule_proposals.append(_proposal_from_agent(
                    br, "business_rule", record_key=rec_key, fallback_name="unnamed_rule"
                ))

            # 3d. Process Constraints & Derived Logic
            constraint_items = [c for c in (state.get("constraints") or []) if isinstance(c, dict)]
            derived_items = [d for d in (state.get("derivedlogic") or []) if isinstance(d, dict)]
            for cd in constraint_items:
                mapped = extract_rule_column_fields(cd, rule_type="constraint", fallback_name="unnamed_constraint")
                rec_key = generate_rule_key(
                    "constraint",
                    mapped["rule_name"],
                    target_table=mapped["target_table"],
                    target_column=mapped["target_column"],
                )
                all_rule_proposals.append(_proposal_from_agent(
                    cd, "constraint", record_key=rec_key, fallback_name="unnamed_constraint"
                ))
            for cd in derived_items:
                mapped = extract_rule_column_fields(cd, rule_type="derived_logic", fallback_name="unnamed_constraint")
                rec_key = generate_rule_key(
                    "derived_logic",
                    mapped["rule_name"],
                    target_table=mapped["target_table"],
                    target_column=mapped["target_column"],
                )
                all_rule_proposals.append(_proposal_from_agent(
                    cd, "derived_logic", record_key=rec_key, fallback_name="unnamed_constraint"
                ))

            # 3e. Process Role Semantics
            for rm in (state.get("rolemappings") or []):
                if not isinstance(rm, dict):
                    continue
                mapped = extract_rule_column_fields(rm, rule_type="role_semantics", fallback_name="unnamed_role")
                t_table, t_col = rule_key_scope(mapped)
                rec_key = generate_rule_key(
                    "role_semantics",
                    mapped["rule_name"],
                    target_table=t_table,
                    target_column=t_col,
                )
                all_rule_proposals.append(_proposal_from_agent(
                    rm, "role_semantics", record_key=rec_key, fallback_name="unnamed_role"
                ))

            # 3f. Process Flows
            for fl in (state.get("flows") or []):
                if not isinstance(fl, dict):
                    continue
                mapped = extract_rule_column_fields(fl, rule_type="flow_state", fallback_name="unnamed_flow")
                t_table, t_col = rule_key_scope(mapped)
                rec_key = generate_rule_key(
                    "flow_state",
                    mapped["rule_name"],
                    target_table=t_table,
                    target_column=t_col,
                )
                all_rule_proposals.append(_proposal_from_agent(
                    fl, "flow_state", record_key=rec_key, fallback_name="unnamed_flow"
                ))

            # 3g. Process Glossary Claims
            for clm in claims:
                if getattr(clm, "claim_type", None) == "glossary_definition":
                    parsed_norm = safe_json_loads(clm.normalized_json) if clm.normalized_json else {}
                    if not isinstance(parsed_norm, dict):
                        parsed_norm = {}
                    glossary_record = {
                        "claim_id": clm.claim_id,
                        "claim_text": clm.claim_text,
                        "source_excerpt": clm.source_excerpt,
                        "normalized_json": parsed_norm,
                        "term": parsed_norm.get("term") or clm.claim_text,
                        "description": parsed_norm.get("definition") or clm.claim_text,
                        "definition": parsed_norm.get("definition"),
                        "scope": parsed_norm.get("scope"),
                    }
                    rec_key = generate_rule_key("glossary", clm.claim_id)
                    all_rule_proposals.append(_proposal_from_agent(
                        glossary_record,
                        "glossary",
                        record_key=rec_key,
                        fallback_name="unnamed_term",
                        extra={"source_claim_ids": [clm.claim_id]},
                    ))

            if plan and plan.mode == "ddl_update":
                affected_keys = set(plan.affected_record_keys)
                new_table_names = set(plan.new_tables)
                new_column_names = {
                    table: set(columns)
                    for table, columns in plan.new_columns.items()
                }
                all_rule_proposals = [
                    proposal
                    for proposal in all_rule_proposals
                    if proposal["record_key"] in affected_keys
                    or proposal.get("target_table") in new_table_names
                    or proposal.get("target_column")
                    in new_column_names.get(proposal.get("target_table"), set())
                ]

            rule_dedupe_audit: Dict[str, Any] = {}
            staged_rules = await staging_service.bulk_upsert_rule_proposals(
                db,
                company_code=company_code,
                connection_id=connection_id,
                run_id=run_id,
                proposals=all_rule_proposals,
                dedupe_audit=rule_dedupe_audit,
            )
            from knowledge_base.governance.rule_validation import (
                CLARIFICATION_RULE_VALIDATION_STATUS,
                RULE_TYPE_TO_GATE2_DOMAIN,
                classify_staged_non_metric_rules,
                gate2_conflicts_for_rules,
            )

            non_metric_counts = classify_staged_non_metric_rules(staged_rules)
            logger.info(
                "[SEGMENT B1][STAGE5] Non-metric governance run_id=%s "
                "accepted=%d clarification_required=%d unvalidated=%d excluded=%d",
                run_id,
                non_metric_counts["accepted"],
                non_metric_counts["clarification_required"],
                non_metric_counts["unvalidated"],
                non_metric_counts["excluded"],
            )
            staged_rules_by_key = {rule.record_key: rule for rule in staged_rules}
            validations: List[Tuple[KBKnowledgeRule, ExpressionValidation]] = []
            for record_key, (_, validation) in metric_validations.items():
                staged_rule = staged_rules_by_key.get(record_key)
                if staged_rule is None:
                    continue
                if staged_rule.governance_state != GovernanceState.PENDING_CLARIFICATION.value:
                    continue
                ask_codes = gate2_metric_finding_codes(getattr(validation, "finding_codes", None) or [])
                if not ask_codes:
                    continue
                validation.finding_codes = ask_codes
                validations.append((staged_rule, validation))

            # Also stamp parked status onto validation_json for incomplete metrics
            for rule in staged_rules:
                if (
                    rule.rule_type == "metric"
                    and rule.governance_state == GovernanceState.PENDING_REVIEW_MANUAL.value
                ):
                    payload = safe_json_loads(rule.validation_json, default={}) or {}
                    if not payload.get("metric_contract", {}).get("parked"):
                        contract = validate_metric_contract(rule)
                        payload["metric_contract"] = {
                            "status": contract.status,
                            "missing_fields": contract.missing_fields,
                            "parked": True,
                        }
                        rule.validation_json = safe_json_dumps(payload)

            # 4. Generate Gate 2 Clarification Questions
            conflict_groups = list(state.get("conflict_groups") or state.get("conflicts") or [])
            for group in conflict_groups:
                record_key = group.get("record_key") or group.get("subject_key")
                rule = staged_rules_by_key.get(record_key)
                options = group.get("options") or []
                if rule is None or len(options) < 2:
                    continue
                rule.governance_state = GovernanceState.PENDING_CLARIFICATION.value
                rule.approval_status = ApprovalStatus.PENDING_REVIEW.value
                rule.validation_json = safe_json_dumps({
                    "status": CLARIFICATION_RULE_VALIDATION_STATUS,
                    "finding_code": group.get("finding_code") or "semantic_agent_flag",
                    "options": options,
                })
                group["linked_id"] = rule.id
                group["domain"] = RULE_TYPE_TO_GATE2_DOMAIN.get(rule.rule_type, rule.rule_type)
            conflict_groups.extend(gate2_conflicts_for_rules(staged_rules))
            cur_round = ((run.current_round if run else 0) or 0) + 1
            q_count = await question_service.generate_and_persist_gate2_questions(
                db,
                company_code=company_code,
                connection_id=connection_id,
                run_id=run_id,
                round=cur_round,
                validations=validations,
                conflict_groups=conflict_groups,
            )

            # ── Narrative log: B1 staging + gate 2 ───────────────────────────
            try:
                if rl_b1:
                    rl_b1.banner("Staging & Gate 2 Results")
                    unique_staged = len(staged_rules)
                    input_n = int(rule_dedupe_audit.get("input_count") or len(all_rule_proposals))
                    dropped_n = int(rule_dedupe_audit.get("dropped_count") or 0)
                    rl_b1.stat("Rule proposals submitted", input_n)
                    rl_b1.stat("Unique rule proposals staged (post-dedupe)", unique_staged)
                    if dropped_n:
                        rl_b1.stat("Duplicate record_keys collapsed", dropped_n)
                        survivors = [
                            str(item.get("survivor_record_key") or item.get("record_key") or "")
                            for item in (rule_dedupe_audit.get("collapsed_keys") or [])
                        ]
                        survivors = [s for s in survivors if s]
                        if survivors:
                            rl_b1.record_list(
                                "Collapsed duplicate keys (survivor)",
                                list(dict.fromkeys(survivors)),
                                max_shown=30,
                            )
                    rule_type_counts: Dict[str, int] = {}
                    for rule in staged_rules:
                        rt = getattr(rule, "rule_type", None) or "unknown"
                        rule_type_counts[rt] = rule_type_counts.get(rt, 0) + 1
                    for rtype, cnt in sorted(rule_type_counts.items()):
                        rl_b1.stat(f"  {rtype}", cnt)
                    rl_b1.blank()
                    rl_b1.stat("Gate 2 clarification questions generated", q_count)
                    if q_count > 0:
                        rl_b1.warning(
                            f"Pipeline is PAUSING — waiting for human answers to {q_count} Gate 2 semantic question(s) (round {cur_round})"
                        )
                    else:
                        rl_b1.ok("No Gate 2 clarification needed — advancing directly to FINAL REVIEW")
            except Exception as _le:
                logger.debug("[KBRunLog] Segment B1 gate2 log error: %s", _le)

            try:
                if rl_b1:
                    rl_b1.banner("Field-population samples (5 per rule type)")
                by_type: Dict[str, List[Dict[str, Any]]] = {}
                for rp in all_rule_proposals:
                    by_type.setdefault(str(rp.get("rule_type") or "unknown"), []).append(rp)
                extra_keys = (
                    "stages",
                    "terminal_states",
                    "primary_table",
                    "status_column",
                    "sql_hint",
                    "sql_fragment",
                    "sql_case_when",
                )
                sample_fields = [
                    "rule_name",
                    "description",
                    "target_table",
                    "target_column",
                    "formula_sql",
                    "aggregation",
                    "null_handling",
                    "business_context",
                    *extra_keys,
                ]
                for rtype in sorted(by_type):
                    sample_rows: List[Dict[str, Any]] = []
                    for rp in by_type[rtype]:
                        row = dict(rp)
                        ev = rp.get("evidence_json")
                        sd = ev.get("structureddata") if isinstance(ev, dict) and isinstance(ev.get("structureddata"), dict) else (ev if isinstance(ev, dict) else {})
                        for extra_key in extra_keys:
                            if extra_key not in row or row.get(extra_key) in (None, "", [], {}):
                                if extra_key in sd:
                                    row[extra_key] = sd.get(extra_key)
                        sample_rows.append(row)
                    log_field_samples(
                        run_id=run_id,
                        kind=f"rule.{rtype}",
                        records=sample_rows,
                        fields=sample_fields,
                        name_key="rule_name",
                        run_log=rl_b1,
                    )
            except Exception as _le:
                logger.warning("[KB-FIELD-SAMPLE] Segment B1 sample log error: %s", _le)

            if await run_service.check_cancellation_requested(
                db,
                run_id=run_id,
                company_code=company_code,
                connection_id=connection_id,
            ):
                await db.rollback()
                return SegmentResult(
                    status="cancelled",
                    next_gate=None,
                    gate_has_items=False,
                    sse_events_emitted=0,
                    error="Cancellation requested before Segment B1 final transition",
                )

            # 5. Atomic State Transition — only real Gate 2 questions block; parked metrics go to final review.
            gate_has_items = q_count > 0
            target_state = WorkflowState.SEMANTIC_CLARIFICATION if gate_has_items else WorkflowState.FINAL_REVIEW
            expected_state = run.workflow_state if run else WorkflowState.SEGMENT_B1_RUNNING

            transitioned = await run_service.transition(
                db,
                run_id=run_id,
                company_code=company_code,
                connection_id=connection_id,
                expected=expected_state,
                target=target_state,
                current_gate=Gate.SEMANTIC_CLARIFICATION.value if gate_has_items else None,
                current_round=cur_round if gate_has_items else (run.current_round if run else 0),
                clear_gate=not gate_has_items,
            )

            if not transitioned:
                await db.rollback()
                logger.info(
                    "[SEGMENT B1] Transition stale for run_id=%s; rolling back worker changes", run_id
                )
                return SegmentResult(
                    status="stale",
                    next_gate=None,
                    gate_has_items=False,
                    sse_events_emitted=0,
                )

            # Update artifact
            artifact = await _get_or_create_pipeline_artifact(
                db,
                company_code=company_code,
                connection_id=connection_id,
            )

            artifact.run_id = run_id
            artifact.pipeline_status = "waiting_for_input" if gate_has_items else "final_review"
            artifact.current_gate = Gate.SEMANTIC_CLARIFICATION.value if gate_has_items else None
            artifact.updated_at = utcnow()

            try:
                from knowledge_base.governance.readiness_service import (
                    ConnectionReadiness,
                    persist_connection_readiness,
                )
                from knowledge_base.governance.utils import safe_json_loads
                stage2 = {}
                if run and getattr(run, "stage2_output_json", None):
                    stage2 = safe_json_loads(run.stage2_output_json, default={}) or {}
                unresolved = int(stage2.get("unresolved_ambiguous_joins") or 0) if isinstance(stage2, dict) else 0
                # Stamp has_sop onto stage2 for later readiness computation
                if run is not None:
                    merged_stage2 = dict(stage2) if isinstance(stage2, dict) else {}
                    merged_stage2["has_sop"] = has_sop
                    merged_stage2["schema_inferred_metrics"] = len(schema_inferred_keys)
                    run.stage2_output_json = json.dumps(merged_stage2, default=str)
                await persist_connection_readiness(
                    db,
                    company_code=company_code,
                    connection_id=connection_id,
                    readiness=ConnectionReadiness(
                        schema_ready=False,
                        analytics_ready=bool(schema_inferred_keys) or bool(state.get("metrics")),
                        join_ready=unresolved <= 0,
                        vector_ready=False,
                        nlsql_ready=False,
                        blocking_reasons=([] if unresolved <= 0 else ["AMBIGUOUS_JOINS"]),
                        details={
                            "phase": "segment_b1",
                            "has_sop": has_sop,
                            "schema_inferred_metrics": len(schema_inferred_keys),
                        },
                    ),
                    has_sop=has_sop,
                    unresolved_ambiguous_joins=unresolved,
                )
            except Exception:
                logger.debug("[SEGMENT B1] readiness persist skipped", exc_info=True)

            if gate_has_items and run is not None:
                from knowledge_base.governance.hitl_display_rewrite import mark_hitl_display_pending

                await mark_hitl_display_pending(
                    db,
                    run=run,
                    gate=Gate.SEMANTIC_CLARIFICATION.value,
                    question_count=q_count,
                )
            elif run is not None:
                from knowledge_base.governance.final_review_snapshot_job import (
                    mark_final_review_snapshot_pending,
                )

                mark_final_review_snapshot_pending(run)

            await db.commit()

            if gate_has_items:
                from knowledge_base.governance.hitl_display_rewrite import enqueue_hitl_display_rewrite

                await enqueue_hitl_display_rewrite(run_id, Gate.SEMANTIC_CLARIFICATION.value)
            else:
                from knowledge_base.governance.final_review_snapshot_job import (
                    enqueue_final_review_snapshot,
                )

                await enqueue_final_review_snapshot(run_id)

            sse_emitted = int(await _emit_progress_event(progress_callback, {
                "event": "hitl_required" if gate_has_items else "segment_b1_complete",
                "gate": Gate.SEMANTIC_CLARIFICATION.value if gate_has_items else None,
                "run_id": run_id,
                "gate_has_items": gate_has_items,
            }))

            logger.info(
                "[SEGMENT B1] Segment B1 complete for run_id=%s. Staged rules and queue. gate_has_items=%s",
                run_id, gate_has_items
            )

            # ── Narrative log: B1 COMPLETE ────────────────────────────────────
            try:
                if rl_b1:
                    rl_b1.section("SEGMENT B1 COMPLETE")
                    rl_b1.stat("Status", "waiting_for_input (Gate 2 open)" if gate_has_items else "completed")
                    rl_b1.stat("Next phase", "SEMANTIC_CLARIFICATION" if gate_has_items else "FINAL_REVIEW")
            except Exception as _le:
                logger.debug("[KBRunLog] Segment B1 complete log error: %s", _le)

            return SegmentResult(
                status="waiting_for_input" if gate_has_items else "completed",
                next_gate=Gate.SEMANTIC_CLARIFICATION.value if gate_has_items else None,
                gate_has_items=gate_has_items,
                sse_events_emitted=sse_emitted,
            )

        except Exception as exc:
            logger.exception("[SEGMENT B1] Execution failed for run_id=%s: %s", run_id, exc)
            if await run_service.check_cancellation_requested(
                db,
                run_id=run_id,
                company_code=company_code,
                connection_id=connection_id,
            ):
                await db.rollback()
                return SegmentResult(
                    status="cancelled",
                    next_gate=None,
                    gate_has_items=False,
                    sse_events_emitted=0,
                    error=f"Cancellation during Segment B1 execution: {exc}",
                )
            # ── Narrative log: Segment B1 FAILED ──────────────────────────────────────
            try:
                if rl_b1:
                    rl_b1.section("SEGMENT B1 — FAILED")
                    rl_b1.error(f"Error type    : {type(exc).__name__}")
                    rl_b1.error(f"Error message : {exc}")
                    rl_b1.error("Failed state  : segment_b1_running")
                    rl_b1.info("Run has been marked FAILED in the database.")
                    rl_b1.info("Check Docker logs for the full traceback.")
                close_kb_run_log(run_id)
            except Exception:
                pass
            try:
                await run_service.mark_failed(
                    db,
                    run_id=run_id,
                    company_code=company_code,
                    connection_id=connection_id,
                    error_class=type(exc).__name__,
                    error_message=str(exc),
                    failed_state="segment_b1_running",
                )
            except Exception:
                logger.exception("[SEGMENT B1] Failed to mark governed run failed for run_id=%s", run_id)

            return SegmentResult(
                status="error",
                next_gate=None,
                gate_has_items=False,
                sse_events_emitted=0,
                error=str(exc),
            )


async def run_segment_b(
    run_id: str,
    company_code: str,
    connection_id: int,
    user_id: int,
    plan: Optional[RunPlan] = None,
    **kwargs: Any,
) -> SegmentResult:
    """
    Segment B compatibility wrapper — delegates to run_segment_b1.
    """
    return await run_segment_b1(
        run_id=run_id,
        company_code=company_code,
        connection_id=connection_id,
        user_id=user_id,
        plan=plan,
        **kwargs,
    )


async def run_segment_c(
    run_id: str,
    company_code: str,
    connection_id: int,
    user_id: int,
    plan: RunPlan
) -> SegmentResult:
    """
    Segment C: Master RDBMS Persistence & Incremental Vector Store Sync.
    Merges approved proposals into master tables with versioning and syncs deltas to Qdrant.
    """
    raise NotImplementedError("run_segment_c will be implemented by Dev A in Phase 2/3.")
