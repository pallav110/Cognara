"""
KB Artifact Store — persists and retrieves KB pipeline artifacts in MySQL.

Replaces the previous file-based storage (kboutput.json / final_graph.json /
knowledge_base_graph.json) with a single `kb_pipeline_artifacts` table row
per (company_code, connection_id).

Public API
----------
upsert_kb_artifact   — save/overwrite the full artifact set after a pipeline run
load_kb_artifact     — fetch the raw ORM row (or None)
load_kb_records_db   — convenience: return just the parsed knowledgebase list
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


async def upsert_kb_artifact(
    db: AsyncSession,
    company_code: str,
    connection_id: int,
    state: Dict[str, Any],
) -> None:
    """INSERT ... ON DUPLICATE KEY UPDATE for (company_code, connection_id).

    Serialises the relevant fields from a completed PipelineState dict:
      - state["knowledgebase"]    → kb_records (JSON array)
      - state["graph"]            → graph_data (JSON object)
      - state["issueslog"]        → issues_log (JSON object with issueslog +
                                     review_records + validation_summary)
    """
    knowledgebase   = state.get("knowledgebase") or []
    graph           = state.get("graph") or {}
    issueslog       = state.get("issueslog") or []
    review_records  = state.get("review_records") or []
    validation_summary = state.get("validation_summary") or {}

    kb_records_json = json.dumps(knowledgebase, default=str)
    graph_data_json = json.dumps(graph, default=str)
    issues_log_json = json.dumps(
        {
            "issueslog": issueslog,
            "review_records": review_records,
            "validation_summary": validation_summary,
        },
        default=str,
    )
    record_count   = len(knowledgebase)
    rejected_count = len(issueslog)

    await db.execute(
        text(
            """
            INSERT INTO kb_pipeline_artifacts
                (company_code, connection_id, kb_records, graph_data, issues_log,
                 record_count, rejected_count, pipeline_status, schema_version)
            VALUES
                (:company_code, :connection_id, :kb_records, :graph_data, :issues_log,
                 :record_count, :rejected_count, 'success', '1.0')
            ON DUPLICATE KEY UPDATE
                kb_records      = VALUES(kb_records),
                graph_data      = VALUES(graph_data),
                issues_log      = VALUES(issues_log),
                record_count    = VALUES(record_count),
                rejected_count  = VALUES(rejected_count),
                pipeline_status = 'success',
                schema_version  = '1.0',
                updated_at      = NOW()
            """
        ),
        {
            "company_code":  company_code,
            "connection_id": connection_id,
            "kb_records":    kb_records_json,
            "graph_data":    graph_data_json,
            "issues_log":    issues_log_json,
            "record_count":  record_count,
            "rejected_count": rejected_count,
        },
    )
    await db.commit()
    logger.info(
        "artifact_store: upserted KB artifact company=%s connection=%s "
        "records=%d rejected=%d",
        company_code, connection_id, record_count, rejected_count,
    )
    try:
        from nlsql.agent_core.graph_join_planner import invalidate_graph_cache
        invalidate_graph_cache(company_code, connection_id)
    except Exception:
        pass  # nlsql.agent_core may not be loaded in all runtime roles


async def load_kb_artifact(
    db: AsyncSession,
    company_code: str,
    connection_id: int = 0,
):
    """Return the raw ORM row for (company_code, connection_id), or None.
    Always returns the most recent row (by created_at DESC) to match
    patch_graph_for_join which also targets the latest artifact.
    """
    from models import KBPipelineArtifact
    from sqlalchemy import select

    result = await db.execute(
        select(KBPipelineArtifact).where(
            KBPipelineArtifact.company_code == company_code,
            KBPipelineArtifact.connection_id == connection_id,
        )
        .order_by(KBPipelineArtifact.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def load_kb_records_db(
    db: AsyncSession,
    company_code: str,
    connection_id: int = 0,
) -> List[Dict[str, Any]]:
    """Return the parsed knowledgebase records list, or [] if not found."""
    row = await load_kb_artifact(db, company_code, connection_id)
    if row is None or not row.kb_records:
        return []
    try:
        return json.loads(row.kb_records)
    except (json.JSONDecodeError, TypeError) as exc:
        logger.warning(
            "artifact_store: failed to parse kb_records for company=%s: %s",
            company_code, exc,
        )
        return []


async def upsert_single_kb_record(
    db: AsyncSession,
    company_code: str,
    connection_id: int,
    record: Dict[str, Any],
) -> bool:
    """Append or replace a single KB record inside kb_pipeline_artifacts.kb_records.

    Only operates if a row already exists for (company_code, connection_id) —
    i.e. the pipeline has been run at least once. Returns True if saved, False
    if no pipeline artifact row exists yet.

    Deduplication key: record["inputhash"]. Any existing record with the same
    inputhash is removed before the new record is appended.
    """
    row = await load_kb_artifact(db, company_code, connection_id)
    if row is None:
        logger.info(
            "upsert_single_kb_record: no artifact row for company=%s connection=%s — skipping",
            company_code, connection_id,
        )
        return False

    try:
        existing: List[Dict[str, Any]] = json.loads(row.kb_records) if row.kb_records else []
    except (json.JSONDecodeError, TypeError):
        existing = []

    input_hash = record.get("inputhash", "")
    if input_hash:
        existing = [r for r in existing if r.get("inputhash") != input_hash]

    existing.append(record)

    await db.execute(
        text(
            """
            UPDATE kb_pipeline_artifacts
               SET kb_records  = :kb_records,
                   record_count = :record_count,
                   updated_at   = NOW()
             WHERE company_code  = :company_code
               AND connection_id = :connection_id
            """
        ),
        {
            "company_code":  company_code,
            "connection_id": connection_id,
            "kb_records":    json.dumps(existing, default=str),
            "record_count":  len(existing),
        },
    )
    await db.commit()
    logger.info(
        "upsert_single_kb_record: saved record id=%s company=%s total_records=%d",
        record.get("id"), company_code, len(existing),
    )
    return True


async def delete_single_kb_record(
    db: AsyncSession,
    company_code: str,
    connection_id: int,
    input_hash: str,
) -> bool:
    """Remove a single KB record from kb_pipeline_artifacts.kb_records by inputhash.

    Returns True if the row existed and was updated, False if no artifact row found.
    """
    row = await load_kb_artifact(db, company_code, connection_id)
    if row is None:
        return False

    try:
        existing: List[Dict[str, Any]] = json.loads(row.kb_records) if row.kb_records else []
    except (json.JSONDecodeError, TypeError):
        existing = []

    updated = [r for r in existing if r.get("inputhash") != input_hash]
    if len(updated) == len(existing):
        return True  # nothing to remove

    await db.execute(
        text(
            """
            UPDATE kb_pipeline_artifacts
               SET kb_records  = :kb_records,
                   record_count = :record_count,
                   updated_at   = NOW()
             WHERE company_code  = :company_code
               AND connection_id = :connection_id
            """
        ),
        {
            "company_code":  company_code,
            "connection_id": connection_id,
            "kb_records":    json.dumps(updated, default=str),
            "record_count":  len(updated),
        },
    )
    await db.commit()
    logger.info(
        "delete_single_kb_record: removed record inputhash=%s company=%s total_records=%d",
        input_hash, company_code, len(updated),
    )
    return True


async def upsert_pipeline_progress(
    db: AsyncSession,
    company_code: str,
    connection_id: int,
    status: str,
    percent: int,
    step: int,
    started_at=None,
    completed_at=None,
) -> None:
    """Upsert pipeline progress columns in kb_pipeline_artifacts. Fire-and-forget safe.

    Only touches pipeline_status, pipeline_percent, pipeline_step, started_at,
    completed_at, and updated_at. Never modifies kb_records, graph_data, etc.

    Uses a CASE guard so a row already marked 'success' by upsert_kb_artifact is
    never overwritten to 'complete' — preserving the completion-status is_ready check.
    """
    try:
        await db.execute(
            text(
                """
                INSERT INTO kb_pipeline_artifacts
                    (company_code, connection_id, pipeline_status,
                     pipeline_percent, pipeline_step, started_at, completed_at)
                VALUES
                    (:company_code, :connection_id, :status,
                     :percent, :step, :started_at, :completed_at)
                ON DUPLICATE KEY UPDATE
                    pipeline_status  = CASE
                                           WHEN VALUES(pipeline_status) = 'complete'
                                                AND pipeline_status = 'success'
                                           THEN 'success'
                                           ELSE VALUES(pipeline_status)
                                       END,
                    pipeline_percent = VALUES(pipeline_percent),
                    pipeline_step    = VALUES(pipeline_step),
                    started_at       = COALESCE(VALUES(started_at), started_at),
                    completed_at     = COALESCE(VALUES(completed_at), completed_at),
                    updated_at       = UTC_TIMESTAMP()
                """
            ),
            {
                "company_code":  company_code,
                "connection_id": connection_id,
                "status":        status,
                "percent":       percent,
                "step":          step,
                "started_at":    started_at,
                "completed_at":  completed_at,
            },
        )
        await db.commit()
        logger.debug(
            "artifact_store: upserted pipeline progress company=%s status=%s percent=%d",
            company_code, status, percent,
        )
    except Exception as exc:
        logger.warning(
            "artifact_store: upsert_pipeline_progress failed company=%s: %s",
            company_code, exc,
        )
