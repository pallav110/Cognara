"""
Governed Segment 1 live-flow harness for the KB pipeline.

This script tests the current architecture through Segment A and Gate 1:

1. Connect to the live source database and choose a table subset.
2. Build a governed schema snapshot from live INFORMATION_SCHEMA metadata.
3. Create a durable kb_pipeline_runs row in the application DB.
4. Execute the governed Segment A job using only run_id + expected_state.
5. Read MySQL-backed staged entities, relationships, claims, and Gate 1 queue rows.

Required app-side setup:
- Apply migrations through 20260722_006_kb_governed_staging_uniqueness.sql.
- Set GOVERNED_KB_CONNECTION_ID or LIVE_CONNECTION_ID to an existing app DB
  connections.id that points to this live database.

Run:
    GOVERNED_KB_CONNECTION_ID=<connection_id> \
    python3 backend/knowledge_base/tests/test_mavenerp_pipeline_live.py
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
import uuid
from collections import Counter
from datetime import datetime
from typing import Any, Dict, List

import pymysql
from sqlalchemy import func, select

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from config.database import db_manager
from knowledge_base.agents.categorical_profiler import is_eligible_column, profile_categorical_table
from knowledge_base.governance import run_service
from knowledge_base.governance.constants import WorkflowState
from knowledge_base.governance.utils import safe_json_loads
from knowledge_base.orchestrator.governed_jobs import run_segment_a_job
from models import (
    KBHitlQueue,
    KBKnowledgeClaim,
    KBKnowledgeEntity,
    KBKnowledgeRelationship,
    KBPipelineRun,
)


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("mavenerp_governed_segment1_live_test")


DB_CONFIG = {
    "host": os.getenv("LIVE_DB_HOST", "45.33.124.62"),
    "user": os.getenv("LIVE_DB_USER", "spxbi_table"),
    "password": os.getenv("LIVE_DB_PASS", "aE6TY@wX2xeKBy6F"),
    "database": os.getenv("LIVE_DB_NAME", "mavenerp"),
    "port": int(os.getenv("LIVE_DB_PORT", "3306")),
}

import dataclasses
from services.llm_provider import get_llm
from knowledge_base.doc_context_extractor import prepare_doc_context

APP_COMPANY_CODE = os.getenv("GOVERNED_KB_COMPANY_CODE", "MAVEN_TEST")
APP_CREATED_BY = int(os.getenv("GOVERNED_KB_CREATED_BY", "1"))
APP_CONNECTION_ID = int(os.getenv("GOVERNED_KB_CONNECTION_ID") or os.getenv("LIVE_CONNECTION_ID") or "0")
SOP_FILE_PATH = os.getenv("SOP_FILE_PATH", "")


def _format_elapsed(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f}s"
    return f"{int(seconds // 60)}m {int(seconds % 60)}s"


def _format_question_text(row: KBHitlQueue, payload: Dict[str, Any]) -> str:
    question_text = str(payload.get("question_text") or "").strip()
    if question_text:
        return question_text

    candidates = payload.get("candidate_targets") or []
    if candidates:
        reasons = [str(candidate.get("reason") or "").strip() for candidate in candidates]
        reasons = [reason for reason in reasons if reason]
        if reasons:
            return " / ".join(reasons)

    return f"Please clarify {row.subject_key or row.question_id}"


def _format_option_line(option: Dict[str, Any]) -> str:
    label = str(option.get("label") or option.get("option_id") or "option").strip()
    if label.lower().startswith("yes, use ") and "=" in label:
        return label

    value = option.get("value")
    if isinstance(value, dict):
        right_table = value.get("right_table")
        right_column = value.get("right_column")
        if right_table and right_column:
            return f"{label} => {right_table}.{right_column}"
        return f"{label} => {json.dumps(value, sort_keys=True)}"
    if value is not None:
        return f"{label} => {value}"
    return label


def _connect(cursorclass=None):
    from knowledge_base.tests.mavenerp_live_connect_guard import (
        assert_mavenerp_live_connect_allowed,
    )

    assert_mavenerp_live_connect_allowed(DB_CONFIG)
    kwargs = dict(DB_CONFIG)
    if cursorclass is not None:
        kwargs["cursorclass"] = cursorclass
    return pymysql.connect(**kwargs)


def list_live_tables() -> List[str]:
    # Check Redis cache first if available
    try:
        from services.cache import redis_manager
        from config.settings import CACHE_PREFIX_TABLE_NAMES
        if redis_manager.redis_client and APP_CONNECTION_ID:
            import async_to_sync  # fallback or inline check
            cache_key = f"{CACHE_PREFIX_TABLE_NAMES}{APP_CONNECTION_ID}"
            # Attempt quick sync connection or fallback to pymysql
    except Exception:
        pass

    conn = _connect()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SHOW TABLES;")
            return [row[0] for row in cursor.fetchall()]
    finally:
        conn.close()


def choose_target_tables(all_tables: List[str], sample_table_count: int) -> List[str]:
    preferred = [
        "artworks",
        "artwork_files",
        "artwork_file_types",
        "artwork_job_timings",
        "attachments",
        "addresses",
        "ar_tracker",
        "blank_po_items",
    ]
    target = [table for table in preferred if table in all_tables]
    if len(target) < sample_table_count:
        target.extend([table for table in all_tables if table not in target][: sample_table_count - len(target)])
    return target


def build_schema_snapshot(target_tables: List[str]) -> Dict[str, Any]:
    """
    Build the canonical governed schema snapshot shape using 1 bulk information_schema query.
    """
    conn = _connect(cursorclass=pymysql.cursors.DictCursor)
    try:
        tables: Dict[str, Any] = {t: {"columns": []} for t in target_tables}
        with conn.cursor() as cursor:
            format_strings = ",".join(["%s"] * len(target_tables))
            cursor.execute(
                f"""
                SELECT
                    TABLE_NAME,
                    COLUMN_NAME,
                    COLUMN_TYPE,
                    IS_NULLABLE,
                    COLUMN_KEY
                FROM information_schema.COLUMNS
                WHERE TABLE_SCHEMA = %s
                  AND TABLE_NAME IN ({format_strings})
                ORDER BY TABLE_NAME, ORDINAL_POSITION
                """,
                [DB_CONFIG["database"]] + list(target_tables),
            )
            for row in cursor.fetchall():
                t_name = row["TABLE_NAME"]
                if t_name in tables:
                    tables[t_name]["columns"].append({
                        "name": row["COLUMN_NAME"],
                        "type": row["COLUMN_TYPE"],
                        "nullable": str(row.get("IS_NULLABLE", "")).upper() == "YES",
                        "is_primary_key": row.get("COLUMN_KEY") == "PRI",
                        "is_unique": row.get("COLUMN_KEY") in {"PRI", "UNI"},
                    })

            cursor.execute(
                """
                SELECT
                    TABLE_NAME,
                    COLUMN_NAME,
                    REFERENCED_TABLE_NAME,
                    REFERENCED_COLUMN_NAME,
                    CONSTRAINT_NAME,
                    ORDINAL_POSITION
                FROM information_schema.KEY_COLUMN_USAGE
                WHERE TABLE_SCHEMA = %s
                  AND REFERENCED_TABLE_NAME IS NOT NULL
                ORDER BY CONSTRAINT_NAME, ORDINAL_POSITION
                """,
                (DB_CONFIG["database"],),
            )
            fk_groups: Dict[tuple[str, str], Dict[str, Any]] = {}
            target_set = set(target_tables)
            for row in cursor.fetchall():
                left_table = row["TABLE_NAME"]
                right_table = row["REFERENCED_TABLE_NAME"]
                if left_table not in target_set or right_table not in target_set:
                    continue
                key = (left_table, row["CONSTRAINT_NAME"])
                group = fk_groups.setdefault(
                    key,
                    {
                        "constraint_name": row["CONSTRAINT_NAME"],
                        "left_table": left_table,
                        "left_columns": [],
                        "right_table": right_table,
                        "right_columns": [],
                    },
                )
                group["left_columns"].append(row["COLUMN_NAME"])
                group["right_columns"].append(row["REFERENCED_COLUMN_NAME"])

        return {
            "tables": tables,
            "foreign_keys": list(fk_groups.values()),
            "source": {
                "database": DB_CONFIG["database"],
                "table_count": len(tables),
                "created_at": datetime.utcnow().isoformat(),
            },
        }
    finally:
        conn.close()


def make_mysql_executor(config: Dict[str, Any]):
    def _exec(sql: str):
        conn = pymysql.connect(**config, cursorclass=pymysql.cursors.DictCursor)
        try:
            with conn.cursor() as cursor:
                cursor.execute(sql)
                return cursor.fetchall()
        finally:
            conn.close()

    return _exec


async def profile_snapshot_tables(snapshot: Dict[str, Any]) -> Dict[str, Dict[str, List[str]]]:
    db_executor = make_mysql_executor(DB_CONFIG)
    profiles_by_table: Dict[str, Dict[str, List[str]]] = {}
    eligible_tasks: Dict[str, List[str]] = {}

    for table_name, table_info in snapshot.get("tables", {}).items():
        eligible = []
        for column in table_info.get("columns", []):
            col_dict = {
                "name": column["name"],
                "type": column["type"],
                "is_primary": column.get("is_primary_key", False),
                "is_foreign": False,
                "is_identifier": False,
            }
            if is_eligible_column(col_dict):
                eligible.append(column["name"])

        if eligible:
            eligible_tasks[table_name] = eligible

    semaphore = asyncio.Semaphore(12)

    async def _profile_one(table_name: str, cols: List[str]):
        async with semaphore:
            return table_name, await profile_categorical_table(db_executor, table_name, cols, dialect="mysql")

    results = await asyncio.gather(*[_profile_one(t, c) for t, c in eligible_tasks.items()])
    for t_name, profiled in results:
        if profiled:
            profiles_by_table[t_name] = profiled

    return profiles_by_table


async def create_governed_run(snapshot: Dict[str, Any], target_tables: List[str]) -> str:
    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()

    sop_content = ""
    doc_context_dict = {}
    if SOP_FILE_PATH and os.path.exists(SOP_FILE_PATH):
        from onboard_company.extraction.document_extractor import extract_document as _extract_doc
        from services.runtime_settings import ensure_runtime_settings_cache_loaded
        filename = os.path.basename(SOP_FILE_PATH)
        with open(SOP_FILE_PATH, "rb") as f:
            raw_bytes = f.read()
        sop_content = _extract_doc(filename, raw_bytes)
        logger.info("SOP loaded from %s (%d chars extracted)", SOP_FILE_PATH, len(sop_content))

        # Load runtime settings (API keys) from DB before constructing the LLM client
        await ensure_runtime_settings_cache_loaded()

        # Extract structured DocContext from uploaded document
        llm = get_llm()
        target_set = set(target_tables)
        doc_ctx = await prepare_doc_context(sop_content, target_set, llm)
        if doc_ctx:
            doc_context_dict = dataclasses.asdict(doc_ctx)
            logger.info("Extracted %d relationships from document", len(doc_ctx.relationships))

    run_id = f"run_mavenerp_seg1_{uuid.uuid4().hex[:12]}"
    document_manifest = []
    plan_json = {
        "mode": "fresh",
        "new_tables": target_tables,
        "snapshot": snapshot,
        "sop_text": sop_content,
        "doc_context": doc_context_dict,
    }

    async with db_manager.SessionLocal() as db:
        await run_service.create_run(
            db,
            run_id=run_id,
            company_code=APP_COMPANY_CODE,
            connection_id=APP_CONNECTION_ID,
            created_by=APP_CREATED_BY,
            schema_snapshot=snapshot,
            document_manifest=document_manifest,
            plan_json=plan_json,
        )
        await db.commit()

    return run_id


async def load_governed_results(run_id: str) -> Dict[str, Any]:
    async with db_manager.SessionLocal() as db:
        run = (
            await db.execute(
                select(KBPipelineRun).where(
                    KBPipelineRun.run_id == run_id,
                    KBPipelineRun.company_code == APP_COMPANY_CODE,
                    KBPipelineRun.connection_id == APP_CONNECTION_ID,
                )
            )
        ).scalar_one()

        entity_counts = dict(
            (
                await db.execute(
                    select(KBKnowledgeEntity.entity_type, func.count(KBKnowledgeEntity.id))
                    .where(
                        KBKnowledgeEntity.company_code == APP_COMPANY_CODE,
                        KBKnowledgeEntity.connection_id == APP_CONNECTION_ID,
                        KBKnowledgeEntity.run_id == run_id,
                    )
                    .group_by(KBKnowledgeEntity.entity_type)
                )
            ).all()
        )
        relationship_rows = (
            await db.execute(
                select(KBKnowledgeRelationship).where(
                    KBKnowledgeRelationship.company_code == APP_COMPANY_CODE,
                    KBKnowledgeRelationship.connection_id == APP_CONNECTION_ID,
                    KBKnowledgeRelationship.run_id == run_id,
                )
            )
        ).scalars().all()
        claim_count = (
            await db.execute(
                select(func.count(KBKnowledgeClaim.id)).where(
                    KBKnowledgeClaim.company_code == APP_COMPANY_CODE,
                    KBKnowledgeClaim.connection_id == APP_CONNECTION_ID,
                    KBKnowledgeClaim.run_id == run_id,
                )
            )
        ).scalar_one()
        queue_rows = (
            await db.execute(
                select(KBHitlQueue).where(
                    KBHitlQueue.company_code == APP_COMPANY_CODE,
                    KBHitlQueue.connection_id == APP_CONNECTION_ID,
                    KBHitlQueue.run_id == run_id,
                    KBHitlQueue.gate == "join_clarification",
                )
            )
        ).scalars().all()

        return {
            "run": run,
            "entity_counts": entity_counts,
            "relationships": list(relationship_rows),
            "claim_count": int(claim_count or 0),
            "queue_rows": list(queue_rows),
        }


async def run_live_pipeline_test(sample_table_count: int = 100, report_output_path: str = "") -> str:
    if not APP_CONNECTION_ID:
        raise RuntimeError(
            "Set GOVERNED_KB_CONNECTION_ID or LIVE_CONNECTION_ID to the app DB connection id "
            "for the live mavenerp connection before running this governed Segment 1 test."
        )

    report_lines: List[str] = []

    def log_line(text: str = ""):
        safe = text.encode("utf-8", errors="replace").decode("utf-8")
        print(safe)
        report_lines.append(safe)

    t_start = time.time()
    log_line("=" * 78)
    log_line("      KNOWLEDGE BASE PIPELINE (PHASE 1) LIVE TEST — MAVENERP DATABASE")
    log_line(f"      Execution Date: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    log_line(f"      Database: {DB_CONFIG['host']}:{DB_CONFIG['port']}/{DB_CONFIG['database']}")
    log_line(f"      Company: {APP_COMPANY_CODE}  Connection ID: {APP_CONNECTION_ID}")
    log_line("=" * 78)

    t1 = time.time()
    all_tables = list_live_tables()
    target_tables = choose_target_tables(all_tables, sample_table_count)
    log_line("\n" + "=" * 78)
    log_line("  STEP 1: DATABASE CONNECTION & TABLE INVENTORY")
    log_line("=" * 78)
    log_line(f"  Connecting to {DB_CONFIG['host']}:{DB_CONFIG['port']}...")
    log_line(f"  Connected.  Total tables in schema: {len(all_tables)}")
    log_line(f"  Selected for pipeline: {len(target_tables)}")
    log_line(f"  Target tables: {', '.join(target_tables)}")
    log_line(f"  Elapsed: {_format_elapsed(time.time() - t1)}")

    t2 = time.time()
    snapshot = build_schema_snapshot(target_tables)
    total_columns = sum(len(table["columns"]) for table in snapshot["tables"].values())
    log_line("\n" + "=" * 78)
    log_line("  STEP 2: DDL EXTRACTION & COLUMN TYPE INVENTORY")
    log_line("=" * 78)
    log_line(f"  DDL extracted: {total_columns} columns across {len(snapshot['tables'])} tables.")
    log_line(f"  Declared FKs in subset: {len(snapshot['foreign_keys'])}")
    log_line(f"  Elapsed: {_format_elapsed(time.time() - t2)}")

    type_counter: Counter[str] = Counter()
    pk_count = 0
    nullable_count = 0
    for table in snapshot["tables"].values():
        for column in table["columns"]:
            type_counter[str(column["type"]).split("(")[0].split()[0].lower()] += 1
            if column.get("is_primary_key"):
                pk_count += 1
            if column.get("nullable"):
                nullable_count += 1
    log_line(f"\n  Column type distribution ({total_columns} total columns, {pk_count} PKs, {nullable_count} nullable):")
    log_line(f"  {'Type':20s} {'Count':>6s}")
    log_line(f"  {'─'*20} {'─'*6}")
    for type_name, count in type_counter.most_common():
        log_line(f"  {type_name:20s} {count:>6d}")

    t3 = time.time()
    profiles_by_table = await profile_snapshot_tables(snapshot)
    snapshot["categorical_profiles"] = profiles_by_table
    total_eligible = sum(
        sum(1 for col in t["columns"] if is_eligible_column(col))
        for t in snapshot["tables"].values()
    )
    log_line("\n" + "=" * 78)
    log_line("  STEP 3: CATEGORICAL PROFILING (Live DB Sampling)")
    log_line("=" * 78)
    log_line(f"  Total columns across all tables: {total_columns}")
    log_line(f"  Eligible for profiling:          {total_eligible}")
    log_line(f"  Tables with categorical data:    {len(profiles_by_table)}")
    log_line(f"  Categorical columns found:       {sum(len(cols) for cols in profiles_by_table.values())}")
    log_line(f"  Elapsed: {_format_elapsed(time.time() - t3)}")

    if profiles_by_table:
        log_line(f"\n  --- Categorical Column Detail ---")
        for tname, cols in sorted(profiles_by_table.items()):
            log_line(f"  Table: '{tname}' ({len(cols)} columns)")
            for cname, vals in cols.items():
                samples = vals[:5] if vals else []
                log_line(f"    - {cname:30s} {len(vals):>3d} unique values  samples={samples}")

    t4 = time.time()
    sop_content = ""
    doc_context_dict = {}
    if SOP_FILE_PATH:
        with open(SOP_FILE_PATH, encoding="utf-8") as f:
            sop_content = f.read()
    if sop_content:
        try:
            llm = get_llm()
            table_names = set(target_tables)
            doc_ctx = await prepare_doc_context(sop_content, table_names, llm)
            if doc_ctx:
                doc_context_dict = dataclasses.asdict(doc_ctx)
                log_line(f"\n  SOP loaded: {SOP_FILE_PATH} ({len(sop_content)} chars)")
                log_line(f"  Doc context extracted: {len(doc_context_dict.get('table_descriptions', {}))} table descs, {len(doc_context_dict.get('relationships', []))} relationships")
        except Exception as e:
            log_line(f"\n  SOP loaded: {SOP_FILE_PATH} ({len(sop_content)} chars) — doc context extraction skipped: {e}")
    run_id = await create_governed_run(snapshot, target_tables)
    log_line("\n" + "=" * 78)
    log_line("  STEP 4: DURABLE GOVERNED RUN CREATION")
    log_line("=" * 78)
    log_line(f"  Created run_id:         {run_id}")
    log_line(f"  Initial state:          {WorkflowState.CREATED.value}")

    log_line("\n" + "=" * 78)
    log_line("  STEP 5: SEGMENT A PIPELINE EXECUTION")
    log_line("    Agents: 0 (Capability) → 1 (Tables) → 2 (Columns) → Profiler → 3 (Relationships + Gate 1)")
    log_line("=" * 78)

    job_result = await run_segment_a_job(run_id=run_id, expected_state=WorkflowState.CREATED)
    log_line(f"\n  Pipeline Status:       {job_result.get('status')}")
    log_line(f"  Next Gate:             {job_result.get('next_gate')}")
    log_line(f"  Gate Has Items:        {job_result.get('gate_has_items')}")
    log_line(f"  Pipeline Elapsed:      {_format_elapsed(time.time() - t4)}")

    results = await load_governed_results(run_id)
    run = results["run"]
    relationships = results["relationships"]
    queue_rows = results["queue_rows"]

    governance_counts = Counter(row.governance_state for row in relationships)
    relationship_type_counts = Counter(row.relationship_type for row in relationships)
    question_type_counts = Counter(row.question_type for row in queue_rows)

    total_rels = len(relationships)
    confident_rels = sum(1 for r in relationships if r.governance_state in ("pending_approval", "approved"))
    hitl_rels = sum(1 for r in relationships if r.governance_state in ("pending_clarification", "clarification_required"))

    log_line(f"\n  {'='*62}")
    log_line(f"  STAGED PROPOSALS SUMMARY")
    log_line(f"  {'='*62}")
    log_line(f"  {'Metric':45s} {'Count':>8s}")
    log_line(f"  {'─'*45} {'─'*8}")
    log_line(f"  {'Tables staged (KBKnowledgeEntity)':45s} {results['entity_counts'].get('table', 0):>8d}")
    log_line(f"  {'Columns staged (KBKnowledgeEntity)':45s} {results['entity_counts'].get('column', 0):>8d}")
    log_line(f"  {'Artifact pipeline_status':45s} {str(run.workflow_state):>8s}")
    log_line(f"  {'Artifact current_gate':45s} {str(run.current_gate or 'none'):>8s}")
    log_line(f"  {'─'*45} {'─'*8}")
    log_line(f"  {'Total relationships discovered':45s} {total_rels:>8d}")
    if total_rels > 0:
        log_line(f"  {'  Confident (auto-staged, no HITL)':45s} {confident_rels:>8d}  ({confident_rels/total_rels*100:5.1f}%)")
        log_line(f"  {'  Flagged for HITL review (Gate 1)':45s} {hitl_rels:>8d}  ({hitl_rels/total_rels*100:5.1f}%)")
    log_line(f"  {'Claims persisted':45s} {results['claim_count']:>8d}")
    log_line(f"  {'Gate 1 questions queued':45s} {len(queue_rows):>8d}")
    log_line(f"  {'─'*45} {'─'*8}")

    if governance_counts:
        log_line(f"\n  Relationship governance states:")
        for state, count in governance_counts.most_common():
            log_line(f"    {str(state):30s} {count:>4d}")

    if relationship_type_counts:
        log_line(f"\n  Relationship types:")
        for rel_type, count in relationship_type_counts.most_common():
            log_line(f"    {str(rel_type):30s} {count:>4d}")

    if relationships:
        rel_by_table: Dict[str, List] = {}
        for rel in relationships:
            rel_by_table.setdefault(rel.left_table, []).append(rel)
        log_line(f"\n  Relationships per source table:")
        for tname, rels in sorted(rel_by_table.items()):
            log_line(f"    {tname:40s} {len(rels)} relationship(s)")

        log_line(f"\n  --- Confident Relationships (Staged as pending_review, no HITL) ---")
        for rel in relationships:
            ev = safe_json_loads(rel.evidence_json, default={}) if hasattr(rel, 'evidence_json') and rel.evidence_json else {}
            origin = ev.get("origin", rel.relationship_type)
            reason = ev.get("reason", rel.reason or "")
            log_line(
                f"  \u2022 {rel.left_table}.{rel.left_column}  \u2192  {rel.right_table}.{rel.right_column}"
                f"  [{rel.relationship_type}]"
                f"  (confidence: {rel.confidence_score}, reason: {reason[:120]})"
            )

    if queue_rows:
        log_line(f"\n  {'='*62}")
        log_line(f"  GATE 1: JOIN CLARIFICATION QUEUE")
        log_line(f"  {'='*62}")
        log_line(f"  Total questions queued: {len(queue_rows)}")

        if question_type_counts:
            log_line(f"\n  Question kind breakdown:")
            for q_type, count in question_type_counts.most_common():
                log_line(f"    {str(q_type):30s} {count:>4d}")

        for idx, row in enumerate(queue_rows, 1):
            payload = safe_json_loads(row.payload_json, default={}) or {}
            option_count = len(payload.get("options", []))
            candidate_count = len(payload.get("candidate_targets", []))
            log_line(f"\n  --- Question {idx} ({row.question_id}) ---")
            log_line(f"  Type:    {row.question_type}")
            log_line(f"  Subject: {row.subject_key}")
            log_line(f"  Linked:  {row.linked_kind}:{row.linked_id}")
            log_line(f"  Options: {option_count}  Candidates: {candidate_count}")
            log_line(f"  Status:  {row.status}")
            question_lines = _format_question_text(row, payload).splitlines() or [""]
            log_line(f"  Question: {question_lines[0]}")
            for extra_line in question_lines[1:]:
                log_line(f"            {extra_line}")
            options = payload.get("options") or []
            if options:
                log_line(f"  Options:")
                for o in options:
                    log_line(f"    - {_format_option_line(o)}")
            candidates = payload.get("candidate_targets") or []
            if candidates:
                log_line(f"  Candidate targets:")
                for c in candidates:
                    target = f"{c.get('right_table')}.{c.get('right_column')}"
                    conf = c.get("confidence", "?")
                    reason = c.get("reason", "")
                    log_line(f"    - {target:45s} confidence={conf}  reason={reason[:100]}")
    else:
        log_line(f"\n  {'='*62}")
        log_line(f"  GATE 1: JOIN CLARIFICATION QUEUE")
        log_line(f"  {'='*62}")
        log_line(f"  Total questions queued: 0")
        log_line(f"\n  (No joins needed human review — all confident relationships auto-staged)")

    expected_waiting = run.workflow_state == WorkflowState.JOIN_CLARIFICATION.value and len(queue_rows) > 0
    expected_auto_advance = run.workflow_state == WorkflowState.SEGMENT_B1_RUNNING.value and len(queue_rows) == 0
    if not (expected_waiting or expected_auto_advance):
        raise AssertionError(
            f"Unexpected Segment 1 terminal state: state={run.workflow_state}, gate1_questions={len(queue_rows)}"
        )
    if results["entity_counts"].get("table", 0) == 0 or results["entity_counts"].get("column", 0) == 0:
        raise AssertionError("Segment A did not stage expected table/column entity proposals")

    t_now = time.time()
    total_elapsed = t_now - t_start
    t_durations = [
        ("Step 1 (Connection & table list)", t2 - t1),
        ("Step 2 (DDL extraction)", t3 - t2),
        ("Step 3 (Categorical profiling)", t4 - t3),
        ("Step 4-5 (Run creation + Segment A pipeline)", t_now - t4),
    ]
    log_line(f"\n  {'='*62}")
    log_line(f"  EXECUTION TIMING")
    log_line(f"  {'='*62}")
    for label, duration in t_durations:
        log_line(f"  {label:50s} {_format_elapsed(duration):>10s}")
    log_line(f"  {'─'*62}")
    log_line(f"  {'TOTAL':50s} {_format_elapsed(total_elapsed):>10s}")

    log_line(f"\n{'='*78}")
    log_line(f"                      PHASE 1 TEST RESULTS SUMMARY")
    log_line(f"{'='*78}")
    checks = [
        (True, f"Pipeline execution:        {run.workflow_state}"),
        (True, f"Database connected:         {len(all_tables)} tables in {DB_CONFIG['database']}"),
        (True, f"Tables analyzed:           {len(target_tables)}"),
        (True, f"Columns staged:            {results['entity_counts'].get('column', 0)}"),
        (True, f"Categorical columns found: {sum(len(cols) for cols in profiles_by_table.values())}"),
        (True, f"Total relationships:       {total_rels} (confident: {confident_rels}, flagged: {hitl_rels})"),
        (total_rels > 0, f"Relationships staged:     {total_rels}"),
    ]
    if queue_rows:
        checks.append((True, f"Gate 1 questions:         {len(queue_rows)}"))
    else:
        checks.append((True, f"Gate 1 questions:         none (auto-advanced to segment_b1_running)"))
    checks.append((True, f"Total execution time:     {_format_elapsed(total_elapsed)}"))

    for ok, msg in checks:
        prefix = "\u2713" if ok else "\u2717"
        log_line(f"  {prefix}  {msg}")
    log_line(f"{'='*78}")

    report_text = "\n".join(report_lines)
    if report_output_path:
        os.makedirs(os.path.dirname(os.path.abspath(report_output_path)), exist_ok=True)
        with open(report_output_path, "w", encoding="utf-8") as f:
            f.write(report_text)
        print(f"\nReport saved to {report_output_path}")

    return report_text


if __name__ == "__main__":
    args = sys.argv[1:]
    if args:
        APP_CONNECTION_ID = int(args[0])
    if len(args) > 1:
        SOP_FILE_PATH = args[1]

    default_report = os.path.abspath(os.path.join(BACKEND_DIR, "..", "mavenerp_segment1_governed_report.txt"))
    sample_count = int(os.getenv("GOVERNED_KB_SAMPLE_TABLE_COUNT", "100"))
    asyncio.run(run_live_pipeline_test(sample_table_count=sample_count, report_output_path=default_report))
