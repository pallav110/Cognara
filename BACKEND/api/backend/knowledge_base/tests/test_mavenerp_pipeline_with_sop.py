"""
Governed Segment 1 live-flow harness for the KB pipeline — WITH SOP DOCUMENT.

Tests the pipeline using both DB schema inference AND an uploaded SOP/relationship
document. The document's joins are extracted via LLM (prepare_doc_context) and
injected into Agent 3 as confirmed FK relationships (confidence=1.0, origin=document).
Ambiguous or schema-mismatched document joins are flagged at Gate 1 for user review.

1. Connect to the live source database and choose a table subset.
2. Build a governed schema snapshot from live INFORMATION_SCHEMA metadata.
3. Extract structured DocContext from the provided SOP file (PDF, CSV, TXT, etc.).
4. Create a durable kb_pipeline_runs row with sop_text + doc_context in plan_json.
5. Execute the governed Segment A job using only run_id + expected_state.
6. Read MySQL-backed staged entities, relationships, claims, and Gate 1 queue rows.

Required app-side setup:
- Apply migrations through 20260722_006_kb_governed_staging_uniqueness.sql.
- Set GOVERNED_KB_CONNECTION_ID or LIVE_CONNECTION_ID to an existing app DB
  connections.id that points to this live database.
- Optionally set SOP_FILE_PATH to a local file (PDF, CSV, TXT, DOCX, XLSX).

Run:
    GOVERNED_KB_CONNECTION_ID=<connection_id> \\
    GOVERNED_KB_COMPANY_CODE=<company_code> \\
    GOVERNED_KB_CREATED_BY=<user_id> \\
    SOP_FILE_PATH=path/to/relationships.pdf \\
    PYTHONPATH=backend \\
    python3 backend/knowledge_base/tests/test_mavenerp_pipeline_with_sop.py
"""

from __future__ import annotations

# Monkey-patch aiomysql dialect do_ping to pass reconnect=False
try:
    from sqlalchemy.dialects.mysql import aiomysql as aiomysql_dialect
    orig_do_ping = aiomysql_dialect.MySQLDialect_aiomysql.do_ping
    def _patched_do_ping(self, dbapi_connection):
        dbapi_connection.ping(False)
    aiomysql_dialect.MySQLDialect_aiomysql.do_ping = _patched_do_ping
except Exception:
    pass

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

from dotenv import load_dotenv
load_dotenv(os.path.join(BACKEND_DIR, ".env"))
load_dotenv(os.path.join(BACKEND_DIR, "..", ".env"))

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

APP_COMPANY_CODE = os.getenv("GOVERNED_KB_COMPANY_CODE", "MAVEN_VIGN")
APP_CREATED_BY = int(os.getenv("GOVERNED_KB_CREATED_BY", "198"))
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


def _dump_detailed_output(path: str, relationships, queue_rows, run_id: str, company: str, conn_id: int):
    lines = []
    def w(s=""):
        lines.append(s)

    w("=" * 120)
    w("  DETAILED RELATIONSHIP DUMP — SOP + SCHEMA PIPELINE")
    w(f"  Run ID: {run_id}")
    w(f"  Company: {company}  Connection: {conn_id}")
    w(f"  Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    w(f"  Total relationships staged: {len(relationships)}")
    w(f"  Total Gate 1 questions:     {len(queue_rows)}")
    w("=" * 120)

    # Confident
    confident = [r for r in relationships if r.governance_state == "PENDING_APPROVAL"]
    clarification = [r for r in relationships if r.governance_state == "PENDING_CLARIFICATION"]
    other = [r for r in relationships if r.governance_state not in ("PENDING_APPROVAL", "PENDING_CLARIFICATION")]

    w("")
    w("\u2500" * 120)
    w("  CONFIDENT RELATIONSHIPS (governance_state = PENDING_APPROVAL)")
    w("\u2500" * 120)
    for r in confident:
        origin = "document" if getattr(r, "source_claim_ids_json", None) else "heuristic"
        evidence = safe_json_loads(getattr(r, "evidence_json", "{}") or "{}")
        doc_ref = evidence.get("document_reference", evidence.get("sop_reference", ""))
        if doc_ref:
            doc_tag = f" doc_ref={doc_ref[:80]}"
        else:
            doc_tag = ""
        w(f"  {r.left_table:42s} .{r.left_column:25s} \u2192 {r.right_table:42s} .{r.right_column:25s} "
          f"[gov={r.governance_state:22s} type={r.relationship_type:12s} conf={r.confidence_score:.3f} origin={origin}]{doc_tag}")

    w("")
    w("\u2500" * 120)
    w("  CLARIFICATION RELATIONSHIPS (governance_state = PENDING_CLARIFICATION)")
    w("\u2500" * 120)
    for r in clarification:
        w(f"  {r.left_table:42s} .{r.left_column:25s} \u2192 {r.right_table:42s} .{r.right_column:25s} "
          f"[gov={r.governance_state:22s} type={r.relationship_type:12s} conf={r.confidence_score:.3f}]")

    if other:
        w("")
        w("\u2500" * 120)
        w(f"  OTHER RELATIONSHIPS ({len(other)})")
        w("\u2500" * 120)
        for r in other:
            w(f"  {r.left_table:42s} .{r.left_column:25s} \u2192 {r.right_table:42s} .{r.right_column:25s} "
              f"[gov={r.governance_state:22s} type={r.relationship_type:12s} conf={r.confidence_score:.3f}]")

    # Summary
    w("")
    w("\u2500" * 120)
    w("  SUMMARY")
    w("\u2500" * 120)
    w(f"    PENDING_APPROVAL (confident):     {len(confident)}")
    w(f"    PENDING_CLARIFICATION:            {len(clarification)}")
    if other:
        w(f"    Other states:                     {len(other)}")
    w(f"    Total:                            {len(relationships)}")

    origin_counts = Counter()
    for r in relationships:
        origin = "document" if getattr(r, "source_claim_ids_json", None) else "heuristic"
        if r.governance_state == "PENDING_APPROVAL":
            origin_counts[f"confident_{origin}"] += 1
        elif r.governance_state == "PENDING_CLARIFICATION":
            origin_counts[f"clarification_{origin}"] += 1
        else:
            origin_counts[f"other_{origin}"] += 1
    if origin_counts:
        w("\n  Breakdown by origin + state:")
        for k, v in origin_counts.most_common():
            w(f"    {k:30s} {v:>4d}")

    # Gate 1 questions
    if queue_rows:
        w("")
        w("\u2500" * 120)
        w("  GATE 1 HITL QUEUE — ALL QUESTIONS")
        w("\u2500" * 120)
        for row in queue_rows:
            payload = safe_json_loads(row.payload_json, default={}) or {}
            question_lines = _format_question_text(row, payload).splitlines() or [""]
            w(f"\n  [{row.question_id}]")
            w(f"  Subject:     {row.subject_key or row.question_id}")
            w(f"  Type:        {row.question_type}")
            w(f"  Question:    {question_lines[0]}")
            for extra_line in question_lines[1:]:
                w(f"               {extra_line}")
            options = payload.get("options") or []
            if options:
                for option in options:
                    w(f"  Option:      {_format_option_line(option)}")
            else:
                candidates = payload.get("candidate_targets") or []
                for candidate in candidates:
                    target = f"{candidate.get('right_table')}.{candidate.get('right_column')}"
                    confidence = candidate.get("confidence")
                    w(f"  Option:      {target} confidence={confidence}")

    w("")
    w("=" * 120)

    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    logger.info("Detailed relationship dump written to %s (%d lines)", path, len(lines))


async def run_live_pipeline_test(sample_table_count: int = 100, report_output_path: str = "", detailed_output_path: str = "") -> str:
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
    log_line("        GOVERNED KB PIPELINE SEGMENT 1 LIVE TEST - MAVENERP DATABASE")
    log_line(f"        Execution Date: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    log_line(f"        Source DB: {DB_CONFIG['host']}:{DB_CONFIG['port']}/{DB_CONFIG['database']}")
    log_line(f"        App Scope: company={APP_COMPANY_CODE} connection_id={APP_CONNECTION_ID}")
    log_line("=" * 78)

    t1 = time.time()
    all_tables = list_live_tables()
    target_tables = choose_target_tables(all_tables, sample_table_count)
    log_line("\nSTEP 1: SOURCE DATABASE INVENTORY")
    log_line(f"  Total tables in schema: {len(all_tables)}")
    log_line(f"  Selected tables:        {len(target_tables)}")
    log_line(f"  Target tables:          {', '.join(target_tables)}")
    log_line(f"  Elapsed:                {_format_elapsed(time.time() - t1)}")

    t2 = time.time()
    snapshot = build_schema_snapshot(target_tables)
    total_columns = sum(len(table["columns"]) for table in snapshot["tables"].values())
    log_line("\nSTEP 2: GOVERNED SCHEMA SNAPSHOT")
    log_line(f"  Snapshot tables:        {len(snapshot['tables'])}")
    log_line(f"  Snapshot columns:       {total_columns}")
    log_line(f"  Declared FKs in subset: {len(snapshot['foreign_keys'])}")
    log_line(f"  Elapsed:                {_format_elapsed(time.time() - t2)}")

    type_counter: Counter[str] = Counter()
    for table in snapshot["tables"].values():
        for column in table["columns"]:
            type_counter[str(column["type"]).split("(")[0].split()[0].lower()] += 1
    log_line("  Column type distribution:")
    for type_name, count in type_counter.most_common():
        log_line(f"    {type_name:18s} {count:>4d}")

    t3 = time.time()
    profiles_by_table = await profile_snapshot_tables(snapshot)
    snapshot["categorical_profiles"] = profiles_by_table
    log_line("\nSTEP 3: CATEGORICAL PROFILING SMOKE CHECK")
    log_line(f"  Tables with profiles:   {len(profiles_by_table)}")
    log_line(f"  Categorical columns:    {sum(len(cols) for cols in profiles_by_table.values())}")
    log_line(f"  Elapsed:                {_format_elapsed(time.time() - t3)}")

    t4 = time.time()
    run_id = await create_governed_run(snapshot, target_tables)
    log_line("\nSTEP 4: DURABLE GOVERNED RUN CREATION")
    log_line(f"  Created run_id:         {run_id}")
    log_line(f"  Initial state:          {WorkflowState.CREATED.value}")

    log_line("\nSTEP 5: GOVERNED SEGMENT A JOB")
    job_result = await run_segment_a_job(run_id=run_id, expected_state=WorkflowState.CREATED)
    log_line(f"  Job status:             {job_result.get('status')}")
    log_line(f"  Next gate:              {job_result.get('next_gate')}")
    log_line(f"  Gate has items:         {job_result.get('gate_has_items')}")
    log_line(f"  Elapsed:                {_format_elapsed(time.time() - t4)}")

    results = await load_governed_results(run_id)
    run = results["run"]
    relationships = results["relationships"]
    queue_rows = results["queue_rows"]

    governance_counts = Counter(row.governance_state for row in relationships)
    relationship_type_counts = Counter(row.relationship_type for row in relationships)
    question_type_counts = Counter(row.question_type for row in queue_rows)

    log_line("\nSTEP 6: MYSQL-BACKED SEGMENT 1 RESULTS")
    log_line(f"  Run workflow_state:     {run.workflow_state}")
    log_line(f"  Run current_gate:       {run.current_gate}")
    log_line(f"  Run current_round:      {run.current_round}")
    log_line(f"  Schema fingerprint:     {run.schema_fingerprint}")
    log_line(f"  Entity tables staged:   {results['entity_counts'].get('table', 0)}")
    log_line(f"  Entity columns staged:  {results['entity_counts'].get('column', 0)}")
    log_line(f"  Relationships staged:   {len(relationships)}")
    log_line(f"  Claims persisted:       {results['claim_count']}")
    log_line(f"  Gate 1 questions:       {len(queue_rows)}")

    if governance_counts:
        log_line("\n  Relationship governance states:")
        for state, count in governance_counts.most_common():
            log_line(f"    {str(state):28s} {count:>4d}")

    if relationship_type_counts:
        log_line("\n  Relationship types:")
        for rel_type, count in relationship_type_counts.most_common():
            log_line(f"    {str(rel_type):28s} {count:>4d}")

    if question_type_counts:
        log_line("\n  Gate 1 question types:")
        for q_type, count in question_type_counts.most_common():
            log_line(f"    {str(q_type):28s} {count:>4d}")

    if relationships:
        log_line("\n  Sample staged relationships:")
        for rel in relationships[:15]:
            log_line(
                f"    {rel.left_table}.{rel.left_column} -> "
                f"{rel.right_table}.{rel.right_column} "
                f"[{rel.governance_state}; {rel.relationship_type}]"
            )

    if queue_rows:
        log_line("\n  Exact Gate 1 join questions:")
        for row in queue_rows[:10]:
            payload = safe_json_loads(row.payload_json, default={}) or {}
            option_count = len(payload.get("options", []))
            log_line(
                f"    {row.question_id} type={row.question_type} "
                f"subject={row.subject_key} linked={row.linked_kind}:{row.linked_id} "
                f"options={option_count}"
            )
            question_lines = _format_question_text(row, payload).splitlines() or [""]
            log_line(f"      Question: {question_lines[0]}")
            for extra_line in question_lines[1:]:
                log_line(f"                {extra_line}")
            options = payload.get("options") or []
            if options:
                for option in options:
                    log_line(f"      Option:   {_format_option_line(option)}")
            else:
                candidates = payload.get("candidate_targets") or []
                for candidate in candidates:
                    target = f"{candidate.get('right_table')}.{candidate.get('right_column')}"
                    confidence = candidate.get("confidence")
                    log_line(f"      Option:   {target} confidence={confidence}")

    expected_waiting = run.workflow_state == WorkflowState.JOIN_CLARIFICATION.value and len(queue_rows) > 0
    expected_auto_advance = run.workflow_state == WorkflowState.SEGMENT_B1_RUNNING.value and len(queue_rows) == 0
    if not (expected_waiting or expected_auto_advance):
        raise AssertionError(
            f"Unexpected Segment 1 terminal state: state={run.workflow_state}, gate1_questions={len(queue_rows)}"
        )
    if results["entity_counts"].get("table", 0) == 0 or results["entity_counts"].get("column", 0) == 0:
        raise AssertionError("Segment A did not stage expected table/column entity proposals")

    # ---- detailed relationship dump ----
    if detailed_output_path:
        _dump_detailed_output(detailed_output_path, relationships, queue_rows, run_id, APP_COMPANY_CODE, APP_CONNECTION_ID)
        log_line(f"\n  Detailed relationships saved to: {detailed_output_path}")

    total_elapsed = time.time() - t_start
    log_line(f"\n  Total Segment 1 latency: {_format_elapsed(total_elapsed)}")
    log_line("\n" + "=" * 78)
    log_line("                            SEGMENT 1 FLOW RESULT")
    log_line("=" * 78)
    log_line("  OK: Durable run created and governed Segment A executed.")
    log_line("  OK: Table/column proposals are staged in MySQL.")
    log_line("  OK: Relationship proposals and claims were inspected in MySQL.")
    if queue_rows:
        log_line("  OK: Gate 1 questions are persisted with linked staged records.")
    else:
        log_line("  OK: No Gate 1 questions were needed; run advanced to segment_b1_running.")
    log_line(f"  Total execution time: {_format_elapsed(total_elapsed)}")
    log_line("=" * 78)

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
    default_detailed = os.path.abspath(os.path.join(BACKEND_DIR, "..", "..", "mavenerp_run_with_sop_detailed.txt"))
    sample_count = int(os.getenv("GOVERNED_KB_SAMPLE_TABLE_COUNT", "100"))
    asyncio.run(run_live_pipeline_test(
        sample_table_count=sample_count,
        report_output_path=default_report,
        detailed_output_path=default_detailed,
    ))
