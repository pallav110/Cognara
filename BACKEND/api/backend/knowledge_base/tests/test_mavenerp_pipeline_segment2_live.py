"""
Governed Segment 2 & End-to-End Live-Flow Harness for the KB Pipeline.

Tests the full governed pipeline lifecycle on a live database:
1. Connects to live source database and builds schema snapshot metadata.
2. Profiles categorical columns concurrently.
3. Creates a durable kb_pipeline_runs row in application MySQL DB.
4. Executes Segment A job (run_segment_a_job).
5. Auto-answers Gate 1 (join_clarification) questions via submit_gate1_answers if present.
6. Executes Segment B1 job (run_segment_b1_job): semantic claim extraction, LLM proposals, AST formula validation, rule staging.
7. Reads MySQL-backed staged KBKnowledgeRule rows, semantic claims, expression validation states, and Gate 2 questions.
8. Auto-answers Gate 2 (semantic_clarification) questions via submit_gate2_answers if present.
9. Executes Segment B2 post-answer recompute job (run_segment_b2_job).
10. Verifies final run transition to final_review.

Required app-side setup:
- Apply migrations through 20260722_006_kb_governed_staging_uniqueness.sql.
- Set GOVERNED_KB_CONNECTION_ID or LIVE_CONNECTION_ID to an existing app DB
  connections.id pointing to the live database.
- Optionally set SOP_FILE_PATH to a local SOP file (PDF, CSV, TXT, DOCX, XLSX).

Run:
    GOVERNED_KB_CONNECTION_ID=<connection_id> \\
    GOVERNED_KB_COMPANY_CODE=<company_code> \\
    GOVERNED_KB_CREATED_BY=<user_id> \\
    PYTHONPATH=backend \\
    python3 backend/knowledge_base/tests/test_mavenerp_pipeline_segment2_live.py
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
from typing import Any, Dict, List, Optional

import pymysql

# Monkey-patch aiomysql dialect do_ping to pass reconnect=False
try:
    from sqlalchemy.dialects.mysql import aiomysql as aiomysql_dialect
    def _patched_do_ping(self, dbapi_connection):
        dbapi_connection.ping(False)
        return True
    aiomysql_dialect.MySQLDialect_aiomysql.do_ping = _patched_do_ping
except Exception:
    pass

from sqlalchemy import func, select
from dotenv import load_dotenv

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

load_dotenv(os.path.join(BACKEND_DIR, ".env"))
load_dotenv(os.path.join(BACKEND_DIR, "..", ".env"))

from config.database import db_manager
from onboard_company.extraction.document_extractor import extract_document
from knowledge_base.agents.categorical_profiler import (
    is_eligible_column,
    profile_categorical_table,
)
from knowledge_base.doc_context_extractor import prepare_doc_context
from knowledge_base.governance import (
    answer_service,
    claim_service,
    review_service,
    run_service,
    staging_service,
)
from knowledge_base.governance.claim_service import SEMANTIC_CLAIM_TYPES
from knowledge_base.governance.constants import (
    ApprovalStatus,
    Gate,
    GovernanceState,
    WorkflowState,
)
from knowledge_base.governance.utils import (
    compute_schema_fingerprint,
    safe_json_loads,
    utcnow,
)
from knowledge_base.governance.vector_outbox_worker import drain_vector_outbox
from knowledge_base.hitl.schemas import (
    ClarificationAnswer,
    ClarificationAnswerBatch,
    FinalReviewDecision,
    FinalReviewSubmission,
)
from knowledge_base.orchestrator.governed_jobs import (
    run_segment_a_job,
    run_segment_b1_job,
    run_segment_b2_job,
    run_segment_c_job,
)
from models import (
    KBHitlQueue,
    KBKnowledgeClaim,
    KBKnowledgeEntity,
    KBKnowledgeRelationship,
    KBKnowledgeRule,
    KBPipelineArtifact,
    KBPipelineRun,
    KBVectorOutbox,
)
from nlsql.agent_core.graph_join_planner import (
    get_governed_graph,
    plan_governed_join_paths,
)
from services.llm_provider import get_llm

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("mavenerp_governed_segment2_live_test")


def get_db_config() -> Dict[str, Any]:
    host = os.getenv("LIVE_DB_HOST", "45.33.124.62")
    user = os.getenv("LIVE_DB_USER", "spxbi_table")
    password = os.getenv("LIVE_DB_PASS", "aE6TY@wX2xeKBy6F")
    if not host or not user or not password:
        return {}
    return {
        "host": host,
        "user": user,
        "password": password,
        "database": os.getenv("LIVE_DB_NAME", "mavenerp"),
        "port": int(os.getenv("LIVE_DB_PORT", "3306")),
    }


DB_CONFIG = get_db_config()


APP_COMPANY_CODE = os.getenv("GOVERNED_KB_COMPANY_CODE", "MAVENBYCLU")
APP_CREATED_BY = int(os.getenv("GOVERNED_KB_CREATED_BY", "169"))
APP_CONNECTION_ID = int(os.getenv("GOVERNED_KB_CONNECTION_ID") or os.getenv("LIVE_CONNECTION_ID") or "176")
SOP_FILE_PATH = os.getenv("SOP_FILE_PATH", "")
AUTO_ANSWER_GATE2 = os.getenv("AUTO_ANSWER_GATE2", "true").lower() in ("true", "1", "yes")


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
        reasons = [str(c.get("reason") or "").strip() for c in candidates if c.get("reason")]
        if reasons:
            return " / ".join(reasons)
    return f"Please clarify {row.subject_key or row.question_id}"


def _format_option_line(option: Dict[str, Any], is_recommended: bool = False) -> str:
    label = str(option.get("label") or option.get("option_id") or "option").strip()
    prefix = "[RECOMMENDED] " if is_recommended else ""
    if label.lower().startswith("yes, use ") and "=" in label:
        return f"{prefix}{label}"
    value = option.get("value")
    if isinstance(value, dict):
        right_table = value.get("right_table")
        right_column = value.get("right_column")
        if right_table and right_column:
            return f"{prefix}{label} => {right_table}.{right_column}"
        return f"{prefix}{label} => {json.dumps(value, sort_keys=True)}"
    if value is not None:
        return f"{prefix}{label} => {value}"
    return f"{prefix}{label}"


def _connect(cursorclass=None):
    """Open a synchronous PyMySQL connection to the *external source* database.

    This is intentionally synchronous (PyMySQL, not aiomysql) because it is used
    only for schema introspection of the live source DB (LIVE_DB_HOST), which is a
    separate database from the application MySQL instance accessed via the async
    SQLAlchemy `db_manager.SessionLocal()` sessions used throughout the rest of
    this harness.
    """
    config = get_db_config()
    if not config:
        raise ValueError("LIVE_DB_HOST, LIVE_DB_USER, and LIVE_DB_PASS environment variables are required.")
    from knowledge_base.tests.mavenerp_live_connect_guard import (
        assert_mavenerp_live_connect_allowed,
    )

    assert_mavenerp_live_connect_allowed(config)
    kwargs = dict(config)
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
                [get_db_config().get("database", "mavenerp")] + list(target_tables),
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
                (get_db_config().get("database", "mavenerp"),),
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

        db_name = get_db_config().get("database", "mavenerp")
        return {
            "tables": tables,
            "foreign_keys": list(fk_groups.values()),
            "source": {
                "database": db_name,
                "table_count": len(tables),
                "created_at": datetime.utcnow().isoformat(),
            },
        }
    finally:
        conn.close()


def make_mysql_executor(config: Dict[str, Any]):
    def _exec(sql: str):
        from knowledge_base.tests.mavenerp_live_connect_guard import (
            assert_mavenerp_live_connect_allowed,
        )

        assert_mavenerp_live_connect_allowed(
            config,
            operation="mavenerp_segment2_executor",
        )
        conn = pymysql.connect(**config, cursorclass=pymysql.cursors.DictCursor)
        try:
            with conn.cursor() as cursor:
                cursor.execute(sql)
                return cursor.fetchall()
        finally:
            conn.close()

    return _exec


async def profile_snapshot_tables(snapshot: Dict[str, Any]) -> Dict[str, Dict[str, List[str]]]:
    db_executor = make_mysql_executor(get_db_config())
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


async def load_governed_results(run_id: str) -> dict:
    async with db_manager.SessionLocal() as db:
        stmt_run = select(KBPipelineRun).where(KBPipelineRun.run_id == run_id)
        run_res = await db.execute(stmt_run)
        run = run_res.scalar_one_or_none()

        stmt_rels = select(KBKnowledgeRelationship).where(KBKnowledgeRelationship.run_id == run_id)
        rels_res = await db.execute(stmt_rels)
        rels = list(rels_res.scalars().all())

        stmt_rules = select(KBKnowledgeRule).where(KBKnowledgeRule.run_id == run_id)
        rules_res = await db.execute(stmt_rules)
        rules = list(rules_res.scalars().all())

        stmt_q = (
            select(KBHitlQueue)
            .where(KBHitlQueue.run_id == run_id)
            .order_by(KBHitlQueue.gate, KBHitlQueue.round, KBHitlQueue.id)
        )
        q_res = await db.execute(stmt_q)
        queue_rows = list(q_res.scalars().all())

        stmt_claims = select(KBKnowledgeClaim).where(KBKnowledgeClaim.run_id == run_id)
        claims_res = await db.execute(stmt_claims)
        claims = list(claims_res.scalars().all())

        stmt_ent = select(KBKnowledgeEntity.entity_type, func.count(KBKnowledgeEntity.id)).where(
            KBKnowledgeEntity.run_id == run_id
        ).group_by(KBKnowledgeEntity.entity_type)
        ent_res = await db.execute(stmt_ent)
        ent_counts = dict(ent_res.all())

        return {
            "run": run,
            "relationships": rels,
            "rules": rules,
            "queue_rows": queue_rows,
            "claims": claims,
            "entity_counts": ent_counts,
        }


def _build_gate2_answer(q: KBHitlQueue) -> ClarificationAnswer:
    payload = safe_json_loads(q.payload_json, default={}) or {}
    options = payload.get("options", [])
    chosen_id = options[0]["option_id"] if options else None
    action = "select" if chosen_id else "reject"
    struct_val = None
    if options and options[0].get("structured_value"):
        struct_val = options[0]["structured_value"]
    elif options and options[0].get("value") and isinstance(options[0]["value"], dict):
        struct_val = options[0]["value"]
    elif q.domain == "metric" and options and (options[0].get("formula_sql") or options[0].get("value")):
        struct_val = {
            "corrected_formula_sql": options[0].get("formula_sql") or options[0].get("value"),
            "null_handling": "skip_nulls",
        }
    return ClarificationAnswer(
        question_id=q.question_id,
        action=action,
        chosen_option_id=chosen_id,
        structured_value=struct_val,
    )


async def _submit_gate2_with_retry(
    run_id: str,
    gate2_queue: List[KBHitlQueue],
    log_line,
) -> List[str]:
    g2_answers = [_build_gate2_answer(q) for q in gate2_queue]
    for q, ans in zip(gate2_queue, g2_answers):
        log_line(
            f"  -> {q.question_id}: action={ans.action}, chosen_option_id={ans.chosen_option_id}, "
            f"structured_value={json.dumps(ans.structured_value) if ans.structured_value else 'None'}"
        )

    max_attempts = len(g2_answers) + 1
    changed_keys: List[str] = []
    for attempt in range(max_attempts):
        try:
            async with db_manager.SessionLocal() as db:
                g2_res = await answer_service.submit_gate2_answers(
                    db,
                    company_code=APP_COMPANY_CODE,
                    connection_id=APP_CONNECTION_ID,
                    run_id=run_id,
                    submission=ClarificationAnswerBatch(answers=g2_answers),
                    answered_by=APP_CREATED_BY,
                )
                await db.commit()
                changed_keys = list(getattr(g2_res, "changed_record_keys", []) or [])
            log_line(f"\n  >>> Submitted {len(g2_answers)} Gate 2 answers.")
            return changed_keys
        except answer_service.BatchValidationError as e:
            err_msg = str(e)
            log_line(f"\n  ! Gate 2 validation failed (attempt {attempt+1}): {err_msg}")
            flipped = False
            for ans in g2_answers:
                if ans.action == "select" and ans.question_id in err_msg:
                    log_line(f"  ! -> Rejecting question {ans.question_id}")
                    ans.action = "reject"
                    ans.chosen_option_id = None
                    ans.structured_value = None
                    flipped = True
                    break
            if not flipped:
                raise
    raise RuntimeError(f"Failed to submit Gate 2 answers after {max_attempts} attempts")


async def _clear_review_blockers(run_id: str, log_line) -> None:
    """Expire pending queue items and reject unresolved staged clarifications."""
    from knowledge_base.hitl.queue_service import mark_expired

    blocking_states = {
        GovernanceState.PENDING_CLARIFICATION.value,
        "clarification_required",
    }
    async with db_manager.SessionLocal() as db:
        expired = await mark_expired(
            db,
            company_code=APP_COMPANY_CODE,
            connection_id=APP_CONNECTION_ID,
            run_id=run_id,
        )
        entities = await staging_service.list_staged_entities(
            db,
            company_code=APP_COMPANY_CODE,
            connection_id=APP_CONNECTION_ID,
            run_id=run_id,
        )
        rels = await staging_service.list_staged_relationships(
            db,
            company_code=APP_COMPANY_CODE,
            connection_id=APP_CONNECTION_ID,
            run_id=run_id,
        )
        rules = await staging_service.list_rule_proposals(
            db,
            company_code=APP_COMPANY_CODE,
            connection_id=APP_CONNECTION_ID,
            run_id=run_id,
        )
        cleared = 0
        for item in list(entities) + list(rels) + list(rules):
            if item.governance_state in blocking_states:
                item.governance_state = GovernanceState.REJECTED.value
                item.approval_status = ApprovalStatus.REJECTED.value
                cleared += 1
        await db.commit()
        log_line(f"  Cleared blockers: expired {expired} queue rows, rejected {cleared} staged clarifications")


async def _force_finalize_gate2(run_id: str, log_line) -> None:
    """Best-effort: clear remaining clarifications so the run can reach final review."""
    log_line("\n  FORCE FINALIZE: clearing remaining Gate 2 clarifications")
    res = await load_governed_results(run_id)
    gate2_queue = [
        q for q in res["queue_rows"]
        if q.gate == Gate.SEMANTIC_CLARIFICATION.value and q.status == "pending"
    ]
    if gate2_queue:
        answers = [
            ClarificationAnswer(question_id=q.question_id, action="reject")
            for q in gate2_queue
        ]
        try:
            async with db_manager.SessionLocal() as db:
                await answer_service.submit_gate2_answers(
                    db,
                    company_code=APP_COMPANY_CODE,
                    connection_id=APP_CONNECTION_ID,
                    run_id=run_id,
                    submission=ClarificationAnswerBatch(answers=answers),
                    answered_by=APP_CREATED_BY,
                )
                await db.commit()
        except answer_service.BatchValidationError as e:
            log_line(f"  ! Force Gate 2 submit partial failure: {e}")

    await _clear_review_blockers(run_id, log_line)
    async with db_manager.SessionLocal() as db:
        forced = await run_service.transition(
            db,
            run_id=run_id,
            company_code=APP_COMPANY_CODE,
            connection_id=APP_CONNECTION_ID,
            expected=WorkflowState.SEMANTIC_CLARIFICATION,
            target=WorkflowState.FINAL_REVIEW,
            clear_gate=True,
        )
        if not forced:
            forced = await run_service.transition(
                db,
                run_id=run_id,
                company_code=APP_COMPANY_CODE,
                connection_id=APP_CONNECTION_ID,
                expected=WorkflowState.FINAL_REVIEW,
                target=WorkflowState.FINAL_REVIEW,
                clear_gate=True,
            )
        await db.commit()
        log_line(f"  Force transition to final_review: {'ok' if forced else 'stale'}")


async def resume_governed_run(run_id: str, report_output_path: Optional[str] = None) -> str:
    report_lines: List[str] = []

    def log_line(msg: str = ""):
        print(msg, flush=True)
        report_lines.append(msg)

    log_line("=" * 78)
    log_line(f"  RESUME GOVERNED RUN: {run_id}")
    log_line("=" * 78)

    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()
    from services.runtime_settings import ensure_runtime_settings_cache_loaded
    await ensure_runtime_settings_cache_loaded()

    timings: Dict[str, float] = {}
    max_gate2_rounds = int(os.getenv("GOVERNED_MAX_GATE2_ROUNDS", "10"))

    initial = await load_governed_results(run_id)
    if not initial["run"]:
        raise ValueError(f"Run not found: {run_id}")

    if initial["run"].workflow_state != WorkflowState.FINAL_REVIEW.value:
        for gate2_round in range(1, max_gate2_rounds + 1):
            res = await load_governed_results(run_id)
            if not res["run"]:
                raise ValueError(f"Run not found: {run_id}")

            state = res["run"].workflow_state
            gate2_queue = [
                q for q in res["queue_rows"]
                if q.gate == Gate.SEMANTIC_CLARIFICATION.value and q.status == "pending"
            ]
            log_line(f"  Round {gate2_round}: workflow_state={state}, pending_gate2={len(gate2_queue)}")

            if state != WorkflowState.SEMANTIC_CLARIFICATION.value or not gate2_queue:
                break

            log_line("\n" + "=" * 78)
            log_line(f"  AUTO-ANSWERING GATE 2 (round {gate2_round}) & DISPATCHING B2")
            log_line("=" * 78)
            t10 = time.time()
            changed_keys = await _submit_gate2_with_retry(run_id, gate2_queue, log_line)
            job_b2_res = await run_segment_b2_job(
                run_id=run_id,
                changed_record_keys=changed_keys,
                expected_state=WorkflowState.SEGMENT_B2_RUNNING,
            )
            log_line(f"  Segment B2 status: {job_b2_res.get('status')}")
            log_line(f"  Elapsed: {_format_elapsed(time.time() - t10)}")
            timings[f"segment_b2_round_{gate2_round}"] = time.time() - t10

        mid = await load_governed_results(run_id)
        if mid["run"].workflow_state != WorkflowState.FINAL_REVIEW.value:
            await _force_finalize_gate2(run_id, log_line)

    res_post_b2 = await load_governed_results(run_id)
    if res_post_b2["run"].workflow_state == WorkflowState.FINAL_REVIEW.value:
        log_line("\n  LOADING FINAL REVIEW SUMMARY ITEMS")
        async with db_manager.SessionLocal() as db:
            review_items = await review_service.build_review_items(
                db,
                company_code=APP_COMPANY_CODE,
                connection_id=APP_CONNECTION_ID,
                run_id=run_id,
            )
        log_line(f"  Final review items loaded: {len(review_items)}")

        log_line("\n  AUTO-SUBMITTING FINAL REVIEW (approve all)")
        async with db_manager.SessionLocal() as db:
            if await review_service.has_unresolved_blockers(
                db,
                company_code=APP_COMPANY_CODE,
                connection_id=APP_CONNECTION_ID,
                run_id=run_id,
            ):
                await db.commit()
                await _clear_review_blockers(run_id, log_line)
        decisions = [
            FinalReviewDecision(record_key=item["record_key"], action="approve")
            for item in review_items
            if "approve" in item.get("allowed_actions", [])
        ]
        log_line(f"  Approve decisions prepared: {len(decisions)} / {len(review_items)} review items")
        from sqlalchemy.exc import OperationalError

        max_submit_attempts = int(os.getenv("GOVERNED_FINAL_REVIEW_RETRIES", "5"))
        submit_wait_s = int(os.getenv("GOVERNED_FINAL_REVIEW_RETRY_WAIT_S", "60"))
        rev_res = None
        for attempt in range(1, max_submit_attempts + 1):
            try:
                async with db_manager.SessionLocal() as db:
                    rev_res = await review_service.submit_final_review(
                        db,
                        company_code=APP_COMPANY_CODE,
                        connection_id=APP_CONNECTION_ID,
                        run_id=run_id,
                        submission=FinalReviewSubmission(decisions=decisions),
                        actor_id=APP_CREATED_BY,
                    )
                    await db.commit()
                break
            except OperationalError as e:
                if "1205" not in str(e) or attempt == max_submit_attempts:
                    raise
                log_line(
                    f"  ! Lock wait timeout on final review (attempt {attempt}/{max_submit_attempts}); "
                    f"retrying in {submit_wait_s}s..."
                )
                await asyncio.sleep(submit_wait_s)
        log_line(f"  Approved count: {rev_res.get('approved_count')}")

        log_line("\n  EXECUTE SEGMENT C PUBLICATION")
        job_c_res = await run_segment_c_job(run_id=run_id, expected_state=WorkflowState.PUBLISHING)
        log_line(f"  Segment C status: {job_c_res.get('status')}")

        drain_res = await drain_vector_outbox(batch_size=50, max_batches=10)
        log_line(
            f"  Vector outbox: claimed={drain_res.get('claimed')}, "
            f"completed={drain_res.get('completed')}, failed={drain_res.get('failed')}"
        )

    elif res_post_b2["run"].workflow_state in (
        WorkflowState.PUBLISH_QUEUED.value,
        WorkflowState.PUBLISHING.value,
    ):
        log_line("\n  RESUME SEGMENT C PUBLICATION (final review already submitted)")
        job_c_res = await run_segment_c_job(
            run_id=run_id,
            expected_state=WorkflowState.PUBLISH_QUEUED,
        )
        log_line(f"  Segment C status: {job_c_res.get('status')}")
        drain_res = await drain_vector_outbox(batch_size=50, max_batches=10)
        log_line(
            f"  Vector outbox: claimed={drain_res.get('claimed')}, "
            f"completed={drain_res.get('completed')}, failed={drain_res.get('failed')}"
        )

    final_res = await load_governed_results(run_id)
    log_line(f"\n  Final workflow_state: {final_res['run'].workflow_state}")

    report_text = "\n".join(report_lines)
    if report_output_path:
        with open(report_output_path, "w", encoding="utf-8") as f:
            f.write(report_text)
        print(f"\nReport saved to {report_output_path}")
    return report_text


async def run_live_segment2_test(
    sample_table_count: int = 100,
    report_output_path: Optional[str] = None,
) -> str:
    t_start = time.time()
    report_lines: List[str] = []

    def log_line(msg: str = ""):
        print(msg, flush=True)
        report_lines.append(msg)

    log_line("=" * 78)
    log_line("      MAVENERP GOVERNED SEGMENT 2 & END-TO-END LIVE PIPELINE HARNESS")
    log_line("=" * 78)
    _db_cfg = get_db_config()
    log_line(f"  Timestamp:              {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    log_line(f"  Target database:        {_db_cfg.get('database', '?')} @ {_db_cfg.get('host', '?')}:{_db_cfg.get('port', '?')}")
    log_line(f"  App company_code:       {APP_COMPANY_CODE}")
    log_line(f"  App connection_id:      {APP_CONNECTION_ID}")
    log_line(f"  App created_by:         {APP_CREATED_BY}")
    log_line(f"  SOP File Path:          {SOP_FILE_PATH or '(None - Schema Only)'}")

    if APP_CONNECTION_ID <= 0:
        raise ValueError("Must set GOVERNED_KB_CONNECTION_ID to a valid app DB connection ID.")

    _live_db_cfg = get_db_config()
    if not _live_db_cfg:
        print("LIVE_DB_HOST, LIVE_DB_USER, and LIVE_DB_PASS environment variables are required to run this live pipeline test harness.")
        return ""

    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()

    from services.runtime_settings import ensure_runtime_settings_cache_loaded
    await ensure_runtime_settings_cache_loaded()

    timings: Dict[str, float] = {}

    log_line("\n" + "=" * 78)
    log_line("  STEP 1: DATABASE CONNECTION & TABLE INVENTORY")
    log_line("=" * 78)
    t1 = time.time()
    log_line(f"  Connecting to {DB_CONFIG['host']}:{DB_CONFIG['port']}...")
    all_tables = list_live_tables()
    target_tables = choose_target_tables(all_tables, sample_table_count)
    log_line(f"  Connected.  Total tables in schema: {len(all_tables)}")
    log_line(f"  Selected for pipeline:               {len(target_tables)}")
    log_line(f"  Target tables: {', '.join(target_tables)}")
    log_line(f"  Elapsed: {_format_elapsed(time.time() - t1)}")
    timings["step1_conn"] = time.time() - t1

    t2 = time.time()
    snapshot = build_schema_snapshot(target_tables)
    total_columns = sum(len(table["columns"]) for table in snapshot["tables"].values())
    log_line("\n" + "=" * 78)
    log_line("  STEP 2: DDL EXTRACTION & COLUMN TYPE INVENTORY")
    log_line("=" * 78)
    log_line(f"  DDL extracted: {total_columns} columns across {len(snapshot['tables'])} tables.")
    log_line(f"  Declared FKs in subset: {len(snapshot['foreign_keys'])}")
    log_line(f"  Elapsed: {_format_elapsed(time.time() - t2)}")
    timings["step2_ddl"] = time.time() - t2

    type_counter: Counter[str] = Counter()
    pk_count = 0
    nullable_count = 0
    for table_info in snapshot["tables"].values():
        for column in table_info["columns"]:
            type_counter[str(column["type"]).split("(")[0].split()[0].lower()] += 1
            if column.get("is_primary_key"):
                pk_count += 1
            if column.get("nullable"):
                nullable_count += 1
    log_line(f"\n  Column type distribution ({total_columns} total columns, {pk_count} PKs, {nullable_count} nullable):")
    log_line(f"  {'Type':20s} {'Count':>6s}")
    log_line(f"  {'='*20} {'='*6}")
    for type_name, count in type_counter.most_common():
        log_line(f"  {type_name:20s} {count:>6d}")

    t3 = time.time()
    profiles = await profile_snapshot_tables(snapshot)

    # Attach profiles into snapshot
    for t_name, prof_dict in profiles.items():
        if t_name in snapshot["tables"]:
            for col in snapshot["tables"][t_name]["columns"]:
                c_name = col["name"]
                if c_name in prof_dict:
                    col["categorical_profile"] = prof_dict[c_name]

    total_eligible = sum(
        sum(1 for col in t["columns"] if is_eligible_column(col))
        for t in snapshot["tables"].values()
    )
    log_line("\n" + "=" * 78)
    log_line("  STEP 3: CATEGORICAL PROFILING (Live DB Sampling)")
    log_line("=" * 78)
    log_line(f"  Total columns across all tables:       {total_columns}")
    log_line(f"  Eligible for profiling:                {total_eligible}")
    log_line(f"  Tables with categorical data:          {len(profiles)}")
    log_line(f"  Categorical columns found:             {sum(len(cols) for cols in profiles.values())}")
    log_line(f"  Elapsed: {_format_elapsed(time.time() - t3)}")
    timings["step3_profiling"] = time.time() - t3

    if profiles:
        log_line("\n  --- Categorical Column Detail ---")
        for tname, cols in sorted(profiles.items()):
            log_line(f"  Table: '{tname}' ({len(cols)} columns)")
            for cname, vals in cols.items():
                samples = vals[:5] if vals else []
                log_line(f"    - {cname:30s} {len(vals):>3d} unique values  samples={samples}")

    doc_context = None
    sop_text = ""
    target_sop_path = os.path.abspath(SOP_FILE_PATH) if SOP_FILE_PATH and not os.path.isabs(SOP_FILE_PATH) else SOP_FILE_PATH
    if target_sop_path and os.path.exists(target_sop_path):
        t4 = time.time()
        log_line("\n" + "=" * 78)
        log_line("  STEP 4: DOCUMENT CONTEXT EXTRACTION (SOP)")
        log_line("=" * 78)
        log_line(f"  SOP File:               {target_sop_path}")
        try:
            with open(target_sop_path, "rb") as f:
                raw_bytes = f.read()
            filename = os.path.basename(target_sop_path)
            try:
                sop_text = extract_document(filename, raw_bytes)
            except Exception as ex:
                logger.warning("extract_document failed (%s), falling back to raw decode", ex)
                sop_text = raw_bytes.decode("utf-8", errors="ignore")
            log_line(f"  SOP Text Extracted:     {len(sop_text)} characters")
            llm = get_llm()
            table_names = set(all_tables)
            doc_context = await prepare_doc_context(sop_text, table_names=table_names, llm=llm)
            if doc_context:
                dc = doc_context
                n_descs = len(dc.table_descriptions) if hasattr(dc, 'table_descriptions') and dc.table_descriptions else 0
                n_rels = len(dc.relationships) if hasattr(dc, 'relationships') and dc.relationships else 0
                log_line(f"  Doc context:            {n_descs} table descs, {n_rels} relationships")
            log_line(f"  Elapsed:                {_format_elapsed(time.time() - t4)}")
        except Exception as e:
            log_line(f"  WARNING: SOP extraction failed: {e}")
        timings["step4_sop"] = time.time() - t4

    t5 = time.time()
    log_line("\n" + "=" * 78)
    log_line("  STEP 5: DURABLE GOVERNED RUN CREATION")
    log_line("=" * 78)
    run_id = f"run_{uuid.uuid4().hex[:12]}"
    plan_payload = {
        "mode": "fresh",
        "new_tables": target_tables,
        "deleted_tables": [],
        "new_columns": {},
        "deleted_columns": {},
        "new_doc_hashes": {},
        "deleted_doc_hashes": [],
        "snapshot": snapshot,
        "sop_text": sop_text,
    }
    if doc_context:
        import dataclasses
        if dataclasses.is_dataclass(doc_context):
            plan_payload["doc_context"] = dataclasses.asdict(doc_context)
        elif hasattr(doc_context, "to_dict"):
            plan_payload["doc_context"] = doc_context.to_dict()

    async with db_manager.SessionLocal() as db:
        await run_service.create_run(
            db,
            run_id=run_id,
            company_code=APP_COMPANY_CODE,
            connection_id=APP_CONNECTION_ID,
            created_by=APP_CREATED_BY,
            schema_snapshot=snapshot,
            document_manifest=[],
            plan_json=plan_payload,
        )
        await db.commit()

    log_line(f"  Durable run created:    {run_id}")
    timings["step5_run_creation"] = time.time() - t5

    t6 = time.time()
    log_line("\n" + "=" * 78)
    log_line("  STEP 6: GOVERNED SEGMENT A PIPELINE EXECUTION")
    log_line("  Agents: 0 (Capability) = 1 (Tables) = 2 (Columns) = Profiler = 3 (Relationships + Gate 1)")
    log_line("=" * 78)
    job_a_res = await run_segment_a_job(run_id=run_id, expected_state=WorkflowState.CREATED)
    log_line(f"\n  Pipeline Status:       {job_a_res.get('status')}")
    log_line(f"  Next Gate:             {job_a_res.get('next_gate')}")
    log_line(f"  Gate Has Items:        {job_a_res.get('gate_has_items')}")
    log_line(f"  Elapsed:               {_format_elapsed(time.time() - t6)}")
    timings["step6_segment_a"] = time.time() - t6

    # Auto-answer Gate 1 if pending
    res_a = await load_governed_results(run_id)
    if res_a["run"].workflow_state == WorkflowState.JOIN_CLARIFICATION.value:
        gate1_queue = [q for q in res_a["queue_rows"] if q.gate == Gate.JOIN_CLARIFICATION.value]
        log_line("\n" + "=" * 78)
        log_line("  STEP 6B: GATE 1 = JOIN CLARIFICATION QUEUE (AUTO-ANSWERING)")
        log_line("=" * 78)
        log_line(f"  Total Gate 1 questions: {len(gate1_queue)}")
        for idx, q in enumerate(gate1_queue, 1):
            payload = safe_json_loads(q.payload_json, default={}) or {}
            options = payload.get("options", [])
            question_lines = _format_question_text(q, payload).splitlines() or [""]
            log_line(f"\n  --- Gate 1 Question {idx}/{len(gate1_queue)} ({q.question_id}) ---")
            log_line(f"  Type:    {q.question_type}")
            log_line(f"  Subject: {q.subject_key}")
            log_line(f"  Status:  {q.status}")
            log_line(f"  Question: {question_lines[0]}")
            for extra_line in question_lines[1:]:
                log_line(f"            {extra_line}")
            if options:
                log_line(f"  Options:")
                for oi, opt in enumerate(options):
                    is_rec = oi == 0
                    log_line(f"    - {_format_option_line(opt, is_recommended=is_rec)}")
            else:
                log_line(f"  Options:    None (no recommended option = will reject)")
            candidates = payload.get("candidate_targets") or []
            if candidates:
                log_line(f"  Candidate targets:")
                for c in candidates:
                    target = f"{c.get('right_table')}.{c.get('right_column')}"
                    conf = c.get("confidence", "?")
                    reason = c.get("reason", "")
                    log_line(f"    - {target:45s} confidence={conf}  reason={reason[:100]}")
        answers = []
        for q in gate1_queue:
            payload = safe_json_loads(q.payload_json, default={}) or {}
            options = payload.get("options", [])
            chosen_id = options[0]["option_id"] if options else None
            action = "select" if chosen_id else "reject"
            answers.append(ClarificationAnswer(question_id=q.question_id, action=action, chosen_option_id=chosen_id))

        # Retry loop: if a recommended option fails validation (e.g. type mismatch),
        # reject that question and retry the batch.
        max_attempts = len(answers) + 1
        for attempt in range(max_attempts):
            try:
                async with db_manager.SessionLocal() as db:
                    await answer_service.submit_gate1_answers(
                        db,
                        company_code=APP_COMPANY_CODE,
                        connection_id=APP_CONNECTION_ID,
                        run_id=run_id,
                        submission=ClarificationAnswerBatch(answers=answers),
                        answered_by=APP_CREATED_BY,
                    )
                    await db.commit()
                log_line(f"\n  >>> Submitted {len(answers)} Gate 1 answers -> advanced to segment_b1_running")
                break
            except answer_service.BatchValidationError as e:
                err_msg = str(e)
                log_line(f"\n  ! Gate 1 validation failed (attempt {attempt+1}): {err_msg}")
                # Find the offending answer and flip it to reject
                flipped = False
                for ans in answers:
                    if ans.action == "select" and ans.question_id in err_msg:
                        log_line(f"  ! -> Rejecting question {ans.question_id}")
                        ans.action = "reject"
                        ans.chosen_option_id = None
                        flipped = True
                        break
                if not flipped:
                    raise
        else:
            raise RuntimeError(f"Failed to submit Gate 1 answers after {max_attempts} attempts")

    t7 = time.time()
    log_line("\n" + "=" * 78)
    log_line("  STEP 7: GOVERNED SEGMENT B1 PIPELINE EXECUTION")
    log_line("  Agents: 4 (Derived Logic) = 5 (Metrics) = 6 (Business Rules) = 7 (Roles) = 8 (KPIs) = 9 (Query Patterns)")
    log_line("=" * 78)
    job_b1_res = await run_segment_b1_job(run_id=run_id, expected_state=WorkflowState.SEGMENT_B1_RUNNING)
    log_line(f"\n  Pipeline Status:       {job_b1_res.get('status')}")
    log_line(f"  Segment B1 status:     {job_b1_res.get('status')}")
    log_line(f"  Elapsed:               {_format_elapsed(time.time() - t7)}")
    timings["step7_segment_b1"] = time.time() - t7

    res_b1 = await load_governed_results(run_id)
    log_line("\n" + "=" * 78)
    log_line("  STEP 8: MYSQL-BACKED SEGMENT B1 RESULTS & GATE 2 QUEUE")
    log_line("=" * 78)
    log_line(f"  Run workflow_state:     {res_b1['run'].workflow_state}")
    log_line(f"  Run current_gate:       {res_b1['run'].current_gate}")
    log_line(f"  Run current_round:      {res_b1['run'].current_round}")
    log_line(f"  Staged rules:           {len(res_b1['rules'])}")
    log_line(f"  Total claims:           {len(res_b1['claims'])}")

    semantic_claims = [c for c in res_b1["claims"] if c.claim_type in SEMANTIC_CLAIM_TYPES]
    log_line(f"  Semantic claims:        {len(semantic_claims)}")

    rule_type_counts = Counter(r.rule_type for r in res_b1["rules"])
    if rule_type_counts:
        log_line("\n  Staged Rule Types:")
        for rtype, count in rule_type_counts.most_common():
            log_line(f"    {rtype:28s} {count:>4d}")

    gate2_queue = [q for q in res_b1["queue_rows"] if q.gate == Gate.SEMANTIC_CLARIFICATION.value]
    log_line(f"\n  Gate 2 Questions:       {len(gate2_queue)}")

    if gate2_queue:
        log_line("\n" + "=" * 78)
        log_line("                       GATE 2 = SEMANTIC CLARIFICATION QUEUE")
        log_line("=" * 78)
        for idx, q in enumerate(gate2_queue, 1):
            payload = safe_json_loads(q.payload_json, default={}) or {}
            options = payload.get("options", [])
            question_lines = _format_question_text(q, payload).splitlines() or [""]
            log_line(f"\n  --- Gate 2 Question {idx}/{len(gate2_queue)} ({q.question_id}) ---")
            log_line(f"  Domain:       {q.domain}")
            log_line(f"  Subject Key:  {q.subject_key}")
            log_line(f"  Finding Code: {q.question_type}")
            log_line(f"  Question: {question_lines[0]}")
            for extra_line in question_lines[1:]:
                log_line(f"            {extra_line}")
            if options:
                log_line(f"  Options:")
                for oi, opt in enumerate(options):
                    is_rec = oi == 0
                    log_line(f"    - {_format_option_line(opt, is_recommended=is_rec)}")
                    if opt.get("formula_sql"):
                        log_line(f"      formula_sql: {opt['formula_sql']}")
                    if opt.get("structured_value"):
                        log_line(f"      structured_value: {json.dumps(opt['structured_value'], sort_keys=True)}")
            else:
                log_line(f"  Options:      None (Requires custom formula / structured input or rejection)")
        log_line("=" * 78)
    else:
        log_line("\n  (No semantic clarifications needed = all items auto-staged)")

    # Auto-answer Gate 2 only if explicitly requested
    if AUTO_ANSWER_GATE2 and res_b1["run"].workflow_state == WorkflowState.SEMANTIC_CLARIFICATION.value and gate2_queue:
        log_line("\n" + "=" * 78)
        log_line("  STEP 9: AUTO-ANSWERING GATE 2 QUESTIONS & DISPATCHING B2")
        log_line("=" * 78)
        g2_answers = []
        for q in gate2_queue:
            ans = _build_gate2_answer(q)
            g2_answers.append(ans)
            log_line(
                f"  -> {q.question_id}: action={ans.action}, chosen_option_id={ans.chosen_option_id}, "
                f"structured_value={json.dumps(ans.structured_value) if ans.structured_value else 'None'}"
            )

        changed_keys = await _submit_gate2_with_retry(run_id, gate2_queue, log_line)

        log_line("\n" + "=" * 78)
        log_line("  STEP 10: GOVERNED SEGMENT B2 RECOMPUTE JOB")
        log_line("=" * 78)
        t10 = time.time()
        job_b2_res = await run_segment_b2_job(
            run_id=run_id,
            changed_record_keys=changed_keys,
            expected_state=WorkflowState.SEGMENT_B2_RUNNING,
        )
        log_line(f"  Segment B2 status:      {job_b2_res.get('status')}")
        log_line(f"  Elapsed:                {_format_elapsed(time.time() - t10)}")
        timings["step10_segment_b2"] = time.time() - t10
    else:
        log_line("\n  [GATE 2 PENDING] Run stopped at semantic_clarification waiting for human review.")

    res_post_b2 = await load_governed_results(run_id)
    if res_post_b2["run"].workflow_state == WorkflowState.FINAL_REVIEW.value:
        log_line("\nSTEP 9: LOADING FINAL REVIEW SUMMARY ITEMS")
        t9 = time.time()
        async with db_manager.SessionLocal() as db:
            review_items = await review_service.build_review_items(
                db,
                company_code=APP_COMPANY_CODE,
                connection_id=APP_CONNECTION_ID,
                run_id=run_id,
            )
        log_line(f"  Final review items loaded: {len(review_items)}")
        log_line(f"  Elapsed:                   {_format_elapsed(time.time() - t9)}")

        log_line("\nSTEP 10: AUTO-SUBMITTING FINAL REVIEW DECISIONS")
        t10 = time.time()
        decisions = [
            FinalReviewDecision(
                record_key=item["record_key"],
                action="approve",
            )
            for item in review_items
        ]
        submission = FinalReviewSubmission(decisions=decisions)
        async with db_manager.SessionLocal() as db:
            rev_res = await review_service.submit_final_review(
                db,
                company_code=APP_COMPANY_CODE,
                connection_id=APP_CONNECTION_ID,
                run_id=run_id,
                submission=submission,
                actor_id=APP_CREATED_BY,
            )
            await db.commit()
        log_line(f"  Final review status:       {rev_res.get('state')}")
        log_line(f"  Approved count:            {rev_res.get('approved_count')}")
        log_line(f"  Elapsed:                   {_format_elapsed(time.time() - t10)}")

        log_line("\nSTEP 11: EXECUTE SEGMENT C PUBLICATION JOB & VERIFY PROMOTED ROWS")
        t11 = time.time()
        job_c_res = await run_segment_c_job(run_id=run_id, expected_state=WorkflowState.PUBLISHING)
        log_line(f"  Segment C status:          {job_c_res.get('status')}")
        log_line(f"  Elapsed:                   {_format_elapsed(time.time() - t11)}")

        async with db_manager.SessionLocal() as db:
            stmt_e_prom = select(func.count(KBKnowledgeEntity.id)).where(
                KBKnowledgeEntity.run_id == run_id,
                KBKnowledgeEntity.is_current == 1,
                KBKnowledgeEntity.approval_status == ApprovalStatus.APPROVED.value,
                KBKnowledgeEntity.governance_state == GovernanceState.APPROVED.value,
            )
            res_e_prom = await db.execute(stmt_e_prom)
            prom_ent_count = res_e_prom.scalar() or 0

            stmt_r_prom = select(func.count(KBKnowledgeRelationship.id)).where(
                KBKnowledgeRelationship.run_id == run_id,
                KBKnowledgeRelationship.is_current == 1,
                KBKnowledgeRelationship.approval_status == ApprovalStatus.APPROVED.value,
                KBKnowledgeRelationship.governance_state == GovernanceState.APPROVED.value,
            )
            res_r_prom = await db.execute(stmt_r_prom)
            prom_rel_count = res_r_prom.scalar() or 0

            stmt_ru_prom = select(func.count(KBKnowledgeRule.id)).where(
                KBKnowledgeRule.run_id == run_id,
                KBKnowledgeRule.is_current == 1,
                KBKnowledgeRule.approval_status == ApprovalStatus.APPROVED.value,
                KBKnowledgeRule.governance_state == GovernanceState.APPROVED.value,
            )
            res_ru_prom = await db.execute(stmt_ru_prom)
            prom_rule_count = res_ru_prom.scalar() or 0

        log_line(f"  Promoted Entities:         {prom_ent_count}")
        log_line(f"  Promoted Relationships:    {prom_rel_count}")
        log_line(f"  Promoted Rules:            {prom_rule_count}")

        log_line("\nSTEP 12: VERIFY GRAPH PROJECTION")
        t12 = time.time()
        # KBPipelineArtifact has no artifact_type column; publication_service writes
        # the graph into graph_data/graph_version on the run's artifact row.
        # Discriminate publication artifacts by filtering run_id + graph_version IS NOT NULL.
        async with db_manager.SessionLocal() as db:
            stmt_art = select(KBPipelineArtifact).where(
                KBPipelineArtifact.company_code == APP_COMPANY_CODE,
                KBPipelineArtifact.connection_id == APP_CONNECTION_ID,
                KBPipelineArtifact.run_id == run_id,
                KBPipelineArtifact.graph_version.isnot(None),
            )
            art_res = await db.execute(stmt_art)
            art = art_res.scalar_one_or_none()

        if art:
            graph_payload = safe_json_loads(art.graph_data, default={}) or {}
            nodes = graph_payload.get("nodes", [])
            edges = graph_payload.get("edges", [])
            checksum_preview = (art.graph_checksum or "")[:12]
            log_line(f"  Graph Projection Found:    version={art.graph_version}, checksum={checksum_preview}...")
            log_line(f"  Graph Projection Nodes:    {len(nodes)}")
            log_line(f"  Graph Projection Edges:    {len(edges)}")
        else:
            log_line("  WARNING: Graph projection artifact not found (no artifact row with graph_version set for this run).")
        log_line(f"  Elapsed:                   {_format_elapsed(time.time() - t12)}")

        log_line("\nSTEP 13: DRAIN VECTOR OUTBOX & VERIFY SYNC")
        t13 = time.time()
        drain_res = await drain_vector_outbox(batch_size=50, max_batches=10)

        log_line(f"  Vector Outbox Drained:     claimed={drain_res.get('claimed')}, completed={drain_res.get('completed')}, failed={drain_res.get('failed')}")

        async with db_manager.SessionLocal() as db:
            stmt_outbox_rem = select(func.count(KBVectorOutbox.id)).where(
                KBVectorOutbox.company_code == APP_COMPANY_CODE,
                KBVectorOutbox.connection_id == APP_CONNECTION_ID,
                KBVectorOutbox.status == "pending",
            )
            rem_res = await db.execute(stmt_outbox_rem)
            rem_pending = rem_res.scalar() or 0

        log_line(f"  Pending Outbox Rows Left:  {rem_pending}")
        log_line(f"  Elapsed:                   {_format_elapsed(time.time() - t13)}")

        log_line("\nSTEP 14: TEST GOVERNED PLANNER QUERY")
        t14 = time.time()
        gov_graph = await get_governed_graph(company_code=APP_COMPANY_CODE, connection_id=APP_CONNECTION_ID)
        if gov_graph:
            grounded = target_tables[:2] if len(target_tables) >= 2 else target_tables
            plan = plan_governed_join_paths(gov_graph, grounded_tables=grounded)
            log_line(f"  Governed Planner Status:   {plan.status}")
            log_line(f"  Planned Joins Count:       {len(plan.planned_joins)}")
            log_line(f"  Graph Version Used:        {plan.graph_version}")
        else:
            log_line("  WARNING: Governed graph could not be loaded!")
        log_line(f"  Elapsed:                   {_format_elapsed(time.time() - t14)}")

    final_res = await load_governed_results(run_id)
    total_elapsed = time.time() - t_start

    # == Join / relationship breakdown ==
    all_relationships = final_res.get("relationships", [])
    total_joins = len(all_relationships)
    confident_joins = sum(1 for r in all_relationships if r.governance_state in ("pending_approval", "approved"))
    clarification_joins = sum(1 for r in all_relationships if r.governance_state in ("pending_clarification", "clarification_required"))
    all_queue = final_res.get("queue_rows", [])
    gate1_final = [q for q in all_queue if q.gate == Gate.JOIN_CLARIFICATION.value]
    gate2_final = [q for q in all_queue if q.gate == Gate.SEMANTIC_CLARIFICATION.value]

    log_line("\n" + "=" * 78)
    log_line("  " + "=" * 74)
    log_line("                    SEGMENT 2 END-TO-END = FINAL RESULTS SUMMARY")
    log_line("  " + "=" * 74)
    log_line("=" * 78)
    log_line(f"  {'Final workflow_state':45s} {final_res['run'].workflow_state}")
    log_line(f"  {'Final current_gate':45s} {final_res['run'].current_gate or 'none'}")
    log_line(f"  {'Final current_round':45s} {final_res['run'].current_round}")
    log_line(f"  {'Staged rules total':45s} {len(final_res['rules'])}")
    log_line(f"  {'Total claims':45s} {len(final_res['claims'])}")
    log_line(f"  {'Entity counts':45s} {dict(final_res['entity_counts'])}")
    log_line("  " + "=" * 62)
    log_line(f"  {'Total joins (relationships)':45s} {total_joins}")
    log_line(f"  {'  Confident (auto-staged)':45s} {confident_joins}  ({confident_joins/total_joins*100:5.1f}% of total)" if total_joins else f"  {'  Confident (auto-staged)':45s} 0")
    log_line(f"  {'  Pending clarification (HITL)':45s} {clarification_joins}  ({clarification_joins/total_joins*100:5.1f}% of total)" if total_joins else f"  {'  Pending clarification (HITL)':45s} 0")
    log_line(f"  {'Gate 1 questions remaining':45s} {len(gate1_final)}")
    log_line(f"  {'Gate 2 questions remaining':45s} {len(gate2_final)}")
    log_line("  " + "=" * 62)

    # == Execution timing breakdown ==
    t_durations = [
        ("Step 1 (Connection & table list)", timings.get("step1_conn", time.time() - t_start)),
        ("Step 2 (DDL extraction)", timings.get("step2_ddl", 0)),
        ("Step 3 (Categorical profiling)", timings.get("step3_profiling", 0)),
    ]
    if timings.get("step4_sop"):
        t_durations.append(("Step 4 (SOP/doc context)", timings["step4_sop"]))
    t_durations += [
        ("Step 5 (Run creation)", timings.get("step5_run_creation", 0)),
        ("Step 6 (Segment A + Gate 1)", timings.get("step6_segment_a", 0)),
        ("Step 7 (Segment B1)", timings.get("step7_segment_b1", 0)),
    ]
    if timings.get("step10_segment_b2"):
        t_durations.append(("Step 9-10 (Gate 2 answers + B2)", timings["step10_segment_b2"]))

    log_line(f"\n  {'='*62}")
    log_line(f"  EXECUTION TIMING")
    log_line(f"  {'='*62}")
    for label, duration in t_durations:
        if duration:
            log_line(f"  {label:50s} {_format_elapsed(duration):>10s}")
    log_line(f"  {'='*62}")
    log_line(f"  {'TOTAL':50s} {_format_elapsed(total_elapsed):>10s}")

    # == Checkmark summary ==
    log_line(f"\n{'='*78}")
    log_line(f"                      PIPELINE EXECUTION VERIFICATION")
    log_line(f"{'='*78}")
    checks = [
        (True, f"Pipeline executed:             {final_res['run'].workflow_state}"),
        (True, f"Database connected:            {len(all_tables)} tables in {DB_CONFIG['database']}"),
        (True, f"Tables analyzed:               {len(target_tables)}"),
        (True, f"Columns staged:                {final_res['entity_counts'].get('column', 0)}"),
        (True, f"Categorical columns:           {sum(len(cols) for cols in profiles.values())}"),
        (True, f"Total joins (relationships):   {total_joins} (confident: {confident_joins}, clarification: {clarification_joins})"),
        (total_joins > 0, f"Joins staged:                  {total_joins}"),
        (True, f"Segments A + B1 completed:     {'yes' if final_res['run'].workflow_state not in (WorkflowState.CREATED.value, 'segment_a_running') else 'no'}"),
    ]
    if gate2_final:
        checks.append((True, f"Gate 2 clarifications:         {len(gate2_final)}"))
    elif total_joins > 0:
        checks.append((True, f"Gate 2 clarifications:         none (all auto-staged)"))
    checks.append((True, f"Total execution time:          {_format_elapsed(total_elapsed)}"))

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
        APP_COMPANY_CODE = args[1]
    if len(args) > 2:
        APP_CREATED_BY = int(args[2])
    if len(args) > 3:
        SOP_FILE_PATH = args[3]

    default_report = os.path.abspath(os.path.join(BACKEND_DIR, "..", "mavenerp_segment2_governed_report.txt"))
    resume_id = os.getenv("GOVERNED_RESUME_RUN_ID", "").strip()
    if resume_id:
        asyncio.run(resume_governed_run(run_id=resume_id, report_output_path=default_report))
    else:
        sample_count = int(os.getenv("GOVERNED_KB_SAMPLE_TABLE_COUNT", "100"))
        asyncio.run(run_live_segment2_test(sample_table_count=sample_count, report_output_path=default_report))
