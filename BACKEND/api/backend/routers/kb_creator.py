"""
KB Creator Router

Three endpoints for local demo and testing:

  GET  /kb/ping          — LLM health check
  POST /kb/build-agent1  — DDL-only: runs Agent 1 only, returns parsed tables
  POST /kb/search        — Query the built KB, return top-K per dimension

Auth: JWT required on all endpoints (uses existing get_current_user dependency).

Input files are read from:
  knowledge_base/inputs/ddl/   — .txt or .sql files containing DDL statements
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, get_args

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import get_db, db_manager
from core.dependencies import get_current_user, require_admin
from models import Connection, User
from utils.permissions import calculate_connection_permission, get_accessible_connection_or_raise
from knowledge_base.hitl.queue_service import get_pending_questions
from knowledge_base.hitl.schemas import ClarificationAnswerBatch, FinalReviewSubmission
from knowledge_base.storage.artifact_store import upsert_pipeline_progress
from schemas import KBCompletionStatus, KBPipelineEvent

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/kb", tags=["KB Creator"])


async def _load_company_run_or_404(
    db: AsyncSession,
    *,
    company_code: str,
    run_id: str,
):
    from knowledge_base.governance.run_service import RunNotFoundError, load_company_run

    try:
        return await load_company_run(
            db,
            company_code=company_code,
            run_id=run_id,
        )
    except RunNotFoundError as exc:
        raise HTTPException(status_code=404, detail="KB pipeline run not found") from exc


def _require_run_creator(run, current_user: User) -> None:
    if getattr(run, "created_by", None) != getattr(current_user, "id", None):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the user who started this KB pipeline run can approve or continue it",
        )


def _require_run_creator_or_admin(run, current_user: User) -> None:
    is_admin = getattr(current_user, "is_admin", False)
    if callable(is_admin):
        is_admin = is_admin()
    if getattr(run, "created_by", None) != getattr(current_user, "id", None) and not is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the run creator or an admin user can cancel this KB pipeline run",
        )


def _reject_if_run_cancelled(run, *, action: str = "modify") -> None:
    """Reject mutating run actions when cancellation is in progress or finalized."""
    from knowledge_base.governance.constants import WorkflowState

    state = getattr(run, "workflow_state", None)
    if state in (WorkflowState.CANCEL_REQUESTED.value, WorkflowState.CANCELLED.value):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot {action} run in state '{state}'",
        )


def _cancel_run_response(run, *, revoke_result: str, message: str) -> dict[str, Any]:
    """Return the same honest cancellation contract for every API path."""
    from knowledge_base.governance.run_service import build_cancellation_projection

    cancellation = build_cancellation_projection(
        workflow_state=run.workflow_state,
        failure_json=run.failure_json,
        completed_at=run.completed_at,
    )
    return {
        "status": "ok",
        "run_id": run.run_id,
        "workflow_state": run.workflow_state,
        "cancel_status": cancellation["status"],
        "is_final": cancellation["is_final"],
        "previous_state": cancellation["previous_state"],
        "cancel_requested_at": cancellation["requested_at"],
        "cancelled_at": cancellation["cancelled_at"],
        "cancellation": cancellation,
        "revoke_result": revoke_result,
        "status_endpoint": f"/kb/runs/{run.run_id}/status",
        "events_endpoint": f"/kb/runs/{run.run_id}/events",
        "message": message,
    }


def _active_kb_run_for_update_stmt(*, company_code: str, connection_id: int):
    from sqlalchemy import select

    from knowledge_base.governance.constants import WorkflowState
    from models import KBPipelineRun

    return (
        select(KBPipelineRun)
        .where(
            KBPipelineRun.company_code == company_code,
            KBPipelineRun.connection_id == connection_id,
            KBPipelineRun.workflow_state.notin_([
                WorkflowState.COMPLETED.value,
                WorkflowState.FAILED.value,
                WorkflowState.EXPIRED.value,
                WorkflowState.CANCELLED.value,
            ]),
        )
        .order_by(KBPipelineRun.created_at.desc(), KBPipelineRun.id.desc())
        .limit(1)
        .with_for_update()
    )

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

_KB_BASE = os.path.dirname(os.path.dirname(__file__))  # API/backend/
_INPUTS_DDL_DIR = os.path.join(_KB_BASE, "knowledge_base", "inputs", "ddl")
_KB_ARTIFACTS_DIR = os.path.join(_KB_BASE, "kb_artifacts")


def _artifact_path(filename: str) -> str:
    os.makedirs(_KB_ARTIFACTS_DIR, exist_ok=True)
    return os.path.join(_KB_ARTIFACTS_DIR, filename)


def _verify_tenant_access(requested_company_code: str, current_user: User) -> str:
    """Enforce tenant isolation by checking requested company_code against current_user.company_id."""
    user_cc = str(getattr(current_user, "company_id", "") or "").strip()
    req_cc = (requested_company_code or "").strip()
    if user_cc and req_cc and req_cc != user_cc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Forbidden: requested company_code '{req_cc}' does not match user company tenant '{user_cc}'",
        )
    return req_cc or user_cc


_WRITE_CONNECTION_PERMISSIONS = frozenset({"edit", "delete"})
_CONNECTION_ACCESS_DENIED = "Connection not found or access denied"


async def _require_connection_access(
    db: AsyncSession,
    *,
    connection_id: int,
    current_user: User,
    write: bool = False,
    detail: str = _CONNECTION_ACCESS_DENIED,
) -> Connection:
    """Load a connection the user may access; optionally require edit/delete for mutations."""
    connection = await get_accessible_connection_or_raise(
        db,
        connection_id=connection_id,
        current_user=current_user,
        detail=detail,
    )
    if write:
        permission = await calculate_connection_permission(current_user, connection, db)
        if permission not in _WRITE_CONNECTION_PERMISSIONS:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=detail,
            )
    return connection


async def _maybe_require_connection_access(
    db: AsyncSession,
    connection_id: Optional[int],
    current_user: User,
    *,
    write: bool = False,
) -> None:
    if connection_id is not None and connection_id > 0:
        await _require_connection_access(
            db,
            connection_id=connection_id,
            current_user=current_user,
            write=write,
        )


async def _user_can_access_connection(
    db: AsyncSession,
    *,
    connection_id: int,
    current_user: User,
    write: bool = False,
) -> bool:
    try:
        await _require_connection_access(
            db,
            connection_id=connection_id,
            current_user=current_user,
            write=write,
        )
        return True
    except HTTPException:
        return False


async def _load_accessible_run_or_404(
    db: AsyncSession,
    *,
    company_code: str,
    run_id: str,
    current_user: User,
    write: bool = False,
):
    run = await _load_company_run_or_404(
        db,
        company_code=company_code,
        run_id=run_id,
    )
    await _require_connection_access(
        db,
        connection_id=int(run.connection_id),
        current_user=current_user,
        write=write,
    )
    return run


# ---------------------------------------------------------------------------
# Input readers
# ---------------------------------------------------------------------------

def _read_ddl_from_inputs() -> str:
    """Read and concatenate all .txt / .sql files from inputs/ddl/."""
    if not os.path.isdir(_INPUTS_DDL_DIR):
        raise FileNotFoundError(f"DDL input folder not found: {_INPUTS_DDL_DIR}")

    parts = []
    for fname in sorted(os.listdir(_INPUTS_DDL_DIR)):
        if fname.lower().endswith((".txt", ".sql")):
            fpath = os.path.join(_INPUTS_DDL_DIR, fname)
            with open(fpath, "r", encoding="utf-8", errors="replace") as f:
                parts.append(f.read())
            logger.info("kb/build: loaded DDL file %s", fname)

    if not parts:
        raise FileNotFoundError(
            f"No .txt or .sql files found in {_INPUTS_DDL_DIR}. "
            "Add your DDL file there and retry."
        )
    return "\n\n".join(parts)


def _infer_file_table_type(table_name: str, row_count: int, columns: List[Dict[str, Any]]) -> str:
    lowered = (table_name or "").lower()
    if any(token in lowered for token in ("bridge", "junction", "map")):
        return "bridge"
    if any(token in lowered for token in ("log", "event", "audit", "history", "activity")):
        return "log_event"
    if any(token in lowered for token in ("lookup", "ref", "reference", "master", "config", "setting", "dimension", "dim")):
        return "reference"
    if row_count >= 1000:
        return "transactional"
    if any(str(col.get("inferred_type") or "").lower() in {"int", "integer", "bigint", "smallint", "tinyint", "float", "double", "decimal", "numeric", "real"} for col in columns):
        return "dimensional"
    return "reference"


def _build_file_table_record(table_row: Dict[str, Any]) -> Dict[str, Any]:
    table_name = str(table_row.get("table_name") or table_row.get("table_key") or "").strip()
    file_columns = table_row.get("columns") or []
    raw_columns: List[Dict[str, Any]] = []
    primary_key: List[str] = []
    has_timestamp = False
    has_status_column = False

    for column_row in file_columns:
        column_name = str(column_row.get("column_name") or column_row.get("source_header_value") or "").strip()
        if not column_name:
            continue
        inferred_type = str(column_row.get("inferred_type") or "TEXT").strip().upper() or "TEXT"
        nullable = bool(column_row.get("is_nullable", True))
        lowered = column_name.lower()
        is_primary = lowered in {"id", f"{table_name.lower()}_id"} if table_name else lowered == "id"
        raw_columns.append({
            "name": column_name,
            "type": inferred_type,
            "nullable": nullable,
            "primary_key": is_primary,
        })
        if is_primary:
            primary_key.append(column_name)
        if any(hint in lowered for hint in ("date", "time", "created", "updated", "modified", "deleted", "timestamp", "at")):
            has_timestamp = True
        if any(hint in lowered for hint in ("status", "state", "flag")):
            has_status_column = True

    row_count = int(table_row.get("row_count") or 0)
    table_name = table_name or f"sheet_{table_row.get('id', 'unknown')}"
    table_type = _infer_file_table_type(table_name, row_count, file_columns)
    confidence = float(table_row.get("confidence_score") or 0.9)

    return {
        "id": f"file_table:{table_row.get('id', table_name)}",
        "type": "table",
        "sourceagent": "agent1",
        "table_name": table_name,
        "schema": "",
        "full_name": table_name,
        "columns": raw_columns,
        "primary_key": primary_key,
        "foreign_keys": [],
        "has_timestamp": has_timestamp,
        "has_status_column": has_status_column,
        "table_type": table_type,
        "confidence": confidence,
        "embeddingtext": f"table: {table_name} [{table_type}] with {len(raw_columns)} detected columns from file source",
        "structureddata": {
            "tablename": table_name,
            "annotations": {
                "businesspurpose": f"File-sourced table with {len(raw_columns)} detected columns",
            },
        },
        "metadata": {
            "tables": [table_name],
            "columns": [f"{table_name}.{col['name']}" for col in raw_columns],
            "tags": ["table", "file_source"],
        },
    }


def _build_file_column_record(table_name: str, table_record: Dict[str, Any], column_row: Dict[str, Any]) -> Dict[str, Any]:
    column_name = str(column_row.get("column_name") or column_row.get("source_header_value") or "").strip()
    inferred_type = str(column_row.get("inferred_type") or "TEXT").strip().upper() or "TEXT"
    lowered = column_name.lower()
    primary_keys = {str(name).lower() for name in table_record.get("primary_key", [])}
    is_primary = lowered in primary_keys
    is_foreign = False
    is_identifier = is_primary or any(hint in lowered for hint in ("id", "key", "code", "uuid", "no", "num"))
    is_metric = inferred_type.lower() in {"int", "integer", "bigint", "smallint", "tinyint", "float", "double", "decimal", "numeric", "real"} and any(
        hint in lowered for hint in ("amount", "total", "price", "qty", "count", "revenue", "cost", "quantity", "value")
    )
    is_temporal = any(hint in lowered for hint in ("date", "time", "created", "updated", "modified", "deleted", "timestamp", "at"))

    if is_primary or is_temporal:
        aggregation = "COUNT" if is_primary else "NONE"
        null_handling = "STRICT"
    elif is_metric:
        aggregation = "SUM"
        null_handling = "COALESCE"
    elif is_identifier or is_foreign:
        aggregation = "COUNT"
        null_handling = "IGNORE"
    else:
        aggregation = "NONE"
        null_handling = "IGNORE"

    confidence = float(column_row.get("confidence_score") or 0.9)
    return {
        "id": f"file_column:{table_name}.{column_name}",
        "type": "column",
        "sourceagent": "agent2",
        "column_id": f"{table_name}.{column_name}",
        "table": table_name,
        "column": column_name,
        "datatype": inferred_type,
        "nullable": bool(column_row.get("is_nullable", True)),
        "is_primary": is_primary,
        "is_foreign": is_foreign,
        "is_identifier": is_identifier,
        "is_metric": is_metric,
        "is_temporal": is_temporal,
        "aggregation": aggregation,
        "null_handling": null_handling,
        "confidence": confidence,
        "flagged_for_review": False,
        "embeddingtext": f"column: {table_name}.{column_name} ({inferred_type}) from file source",
        "structureddata": {
            "table": table_name,
            "column": column_name,
            "datatype": inferred_type,
        },
        "metadata": {
            "tables": [table_name],
            "columns": [f"{table_name}.{column_name}"],
            "tags": ["column", "file_source"],
        },
    }


async def _run_file_source_kb_pipeline(
    *,
    db: AsyncSession,
    current_user: User,
    connection: Connection,
) -> Dict[str, Any]:
    from knowledge_base.models.schema_contract import validate_column, validate_table
    from knowledge_base.storage.artifact_store import upsert_kb_artifact
    from knowledge_base.storage.qdrant_kb_store import store_kb_records
    from services.file_ingestion.service import spreadsheet_inspection_service

    company_code = str(current_user.company_id)
    logger.info("[FILE-KB] Starting file-source KB pipeline company=%s connection_id=%s", company_code, connection.id)

    parsed_tables = await spreadsheet_inspection_service.list_tables(db, connection_id=connection.id)
    file_tables = parsed_tables.get("tables") or []
    logger.info("[FILE-KB] Detected tables from file parse: %d", len(file_tables))

    if not file_tables:
        logger.error("[FILE-KB] No detected tables found — parse must run first (company=%s connection_id=%s)", company_code, connection.id)
        raise ValueError("No file-detected tables were found for this Excel/GSheet connection. Run file parsing first.")

    knowledgebase: List[Dict[str, Any]] = []
    issueslog: List[Dict[str, Any]] = []
    table_count = 0
    column_count = 0

    for table_row in file_tables:
        table_record = _build_file_table_record(table_row)
        table_count += 1
        if validate_table(table_record):
            knowledgebase.append(table_record)
            logger.info("[FILE-KB] agent1 table accepted: %s (%d columns)", table_record["table_name"], len(table_record["columns"]))
        else:
            issueslog.append({
                **table_record,
                "_validation_type": "schema",
                "_validation_error": "Invalid file-detected table record",
            })
            logger.warning("[FILE-KB] agent1 table rejected (validation failed): %s", table_record["table_name"])

        for column_row in table_row.get("columns") or []:
            column_record = _build_file_column_record(table_record["table_name"], table_record, column_row)
            column_count += 1
            if validate_column(column_record):
                knowledgebase.append(column_record)
            else:
                issueslog.append({
                    **column_record,
                    "_validation_type": "schema",
                    "_validation_error": "Invalid file-detected column record",
                })
                logger.warning("[FILE-KB] agent2 column rejected: %s.%s", table_record["table_name"], column_record.get("column"))

    logger.info("[FILE-KB] agent1 done: %d tables | agent2 done: %d columns | accepted: %d | rejected: %d",
                table_count, column_count, len(knowledgebase), len(issueslog))

    store_result = await store_kb_records(
        knowledgebase,
        company_code=company_code,
        connection_id=connection.id,
    )
    logger.info("[FILE-KB] Qdrant store complete — stored: %d failed: %d",
                store_result.get("stored_records", 0), store_result.get("failed_records", 0))

    pipeline_state = {
        "knowledgebase": knowledgebase,
        "issueslog": issueslog,
        "review_records": [],
        "validation_summary": {
            "mode": "file_source",
            "table_count": table_count,
            "column_count": column_count,
            "accepted_records": len(knowledgebase),
            "rejected_records": len(issueslog),
            "stored_records": store_result.get("stored_records", 0),
            "failed_records": store_result.get("failed_records", 0),
        },
        "graph": {},
    }
    await upsert_kb_artifact(db, company_code=company_code, connection_id=connection.id, state=pipeline_state)
    await upsert_pipeline_progress(
        db,
        company_code=company_code,
        connection_id=connection.id,
        status="success",
        percent=100,
        step=3,
    )

    return {
        "status": "success",
        "message": "File-source KB pipeline executed using detected tables and columns",
        "knowledgebase": knowledgebase,
        "execution_summary": {
            "total_tables": table_count,
            "total_columns": column_count,
            "total_relationships": 0,
            "total_constraints": 0,
            "total_metrics": 0,
            "total_derived_logic": 0,
            "total_business_rules": 0,
            "total_role_mappings": 0,
            "total_flows": 0,
            "total_kpis": 0,
            "total_query_patterns": 0,
        },
        "validation_summary": pipeline_state["validation_summary"],
        "final_kb_records": len(knowledgebase),
        "issues_log_records": len(issueslog),
        "output_files": {
            "kb_json": str(_artifact_path("kboutput.json")),
            "graph_json": str(_artifact_path("graph.json")),
            "issues_json": str(_artifact_path("issueslog.json")),
        },
    }


# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------

class KBSearchRequest(BaseModel):
    query: str
    top_k: int = 5


# ---------------------------------------------------------------------------
# 1. LLM Ping — health check
# ---------------------------------------------------------------------------

@router.get("/ping")
async def kb_ping(
    current_user: User = Depends(get_current_user),
):
    """
    Call the configured LLM with a simple 'say hi' prompt.
    Use this to verify the LLM API key is working before running a full KB build.
    """
    try:
        from services.llm_provider import get_llm_lite
        llm = get_llm_lite()
        response = llm.invoke("Say hi in one sentence and tell me what model you are.")
        content = response.content if hasattr(response, "content") else str(response)
        return {
            "status": "ok",
            "llm_response": content,
            "model_hint": "gpt-5.6-luna (via runtime settings)",
        }
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"LLM not available: {str(e)}",
        )


# ---------------------------------------------------------------------------
# 2. KB Build Agent 1 — parse DDL, return tables
# ---------------------------------------------------------------------------

@router.post("/build-agent1")
async def kb_build_agent1(
    current_user: User = Depends(get_current_user),
):
    """
    Run Agent 1 only against the DDL input files.

    Reads DDL from: knowledge_base/inputs/ddl/  (.txt or .sql files)

    Returns the parsed table catalog directly in the response and saves:
      kb_artifacts/structural/agent1_tables.json

    No body needed — just call with your JWT token.
    """
    try:
        ddl = _read_ddl_from_inputs()
    except FileNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    try:
        from knowledge_base.agents.agent1_tables import agent1a_table_parser, agent1b_table_classifier

        logger.info("KB Agent 1 build triggered by user %s (DDL: %d chars)", current_user.id, len(ddl))

        state: Dict[str, Any] = {"ddl": ddl, "sop": ""}
        state = agent1a_table_parser(state)
        logger.info(
            "kb_build_agent1: agent1a returned — tables=%d error=%r",
            len(state.get("tables", [])),
            state.get("error"),
        )

        if state.get("error") and not state.get("tables"):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=state.get("error"),
            )

        state = agent1b_table_classifier(state)

        tables = state.get("tables", [])

        # Save output file
        structural_dir = os.path.join(_KB_ARTIFACTS_DIR, "structural")
        os.makedirs(structural_dir, exist_ok=True)
        out_path = os.path.join(structural_dir, "agent1_tables.json")
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(tables, f, indent=2, default=str)

        # Store minimal KB records in DB so /kb/search works
        records = []
        for t in tables:
            records.append({
                "type": "table",
                "source_agent": "agent1",
                "table_name": t.get("table_name"),
                "table_type": t.get("table_type"),
                "primary_key": t.get("primary_key"),
                "has_timestamp": t.get("has_timestamp"),
                "has_status_column": t.get("has_status_column"),
                "confidence": 0.95,
                "embedding_text": f"table: {t.get('table_name')} [{t.get('table_type')}]",
                "flagged_for_review": False,
            })
        from knowledge_base.storage.artifact_store import upsert_kb_artifact
        from config.database import db_manager
        try:
            async with db_manager.SessionLocal() as _db:
                await upsert_kb_artifact(
                    _db,
                    str(current_user.company_id),
                    0,
                    {"knowledgebase": records, "graph": None, "issueslog": [], "review_records": [], "validation_summary": {}},
                )
        except Exception as _ae:
            logger.warning("kb_build_agent1: artifact upsert failed (non-fatal): %s", _ae)

        # Build a compact summary per table_type
        type_counts: Dict[str, int] = {}
        for t in tables:
            tt = t.get("table_type", "unknown")
            type_counts[tt] = type_counts.get(tt, 0) + 1

        return {
            "status": "completed",
            "triggered_by": current_user.username,
            "ddl_chars": len(ddl),
            "summary": {
                "total_tables": len(tables),
                "by_type": type_counts,
                "total_columns": sum(len(t.get("columns", [])) for t in tables),
                "total_fks": sum(len(t.get("foreign_keys", [])) for t in tables),
            },
            "tables": [
                {
                    "table_name": t["table_name"],
                    "table_type": t.get("table_type"),
                    "columns": [c["name"] for c in t.get("columns", [])],
                    "primary_key": t.get("primary_key"),
                    "foreign_keys": t.get("foreign_keys"),
                    "has_timestamp": t.get("has_timestamp"),
                    "has_status_column": t.get("has_status_column"),
                }
                for t in tables
            ],
            "artifact": out_path,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("KB Agent 1 build failed")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"KB Agent 1 build failed: {str(e)}",
        )


# ---------------------------------------------------------------------------
# 3. KB Records — fetch accepted knowledgebase records from DB
# ---------------------------------------------------------------------------

@router.get("/records")
async def kb_get_records(
    company_code: str = Query(..., description="Company code used when the pipeline was run"),
    connection_id: int = Query(default=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Fetch the accepted knowledgebase records for a company from the database.

    Returns all records (tables, columns, joins, metrics, KPIs, etc.) stored
    after the last successful pipeline run for the given company_code.
    """
    company_code = _verify_tenant_access(company_code, current_user)
    await _maybe_require_connection_access(db, connection_id, current_user)
    from knowledge_base.storage.artifact_store import load_kb_artifact, load_kb_records_db

    row = await load_kb_artifact(db, company_code, connection_id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No KB artifact found for company '{company_code}'. Run /kb/run-full-pipeline first.",
        )

    records = await load_kb_records_db(db, company_code, connection_id)

    return {
        "company_code":    company_code,
        "connection_id":   connection_id,
        "pipeline_status": row.pipeline_status,
        "total_records":   len(records),
        "updated_at":      row.updated_at.isoformat() if row.updated_at else None,
        "records":         records,
    }


# ---------------------------------------------------------------------------
# 4. KB Graph — fetch serialized schema knowledge graph from DB
# ---------------------------------------------------------------------------

@router.get("/graph")
async def kb_get_graph(
    company_code: str = Query(..., description="Company code used when the pipeline was run"),
    connection_id: int = Query(default=0),
    include_diagram: bool = Query(
        True,
        description=(
            "Add the backward-compatible diagram projection containing tables, "
            "columns, PK/FK metadata, relationships, and business knowledge"
        ),
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Fetch the serialized knowledge graph for a company from the database.

    Returns the graph_data JSON produced by the full pipeline.  By default an
    additive ``diagram`` object is included for frontend database-diagram UIs.
    Existing graph keys remain unchanged.  Pass ``include_diagram=false`` for
    the exact legacy topology-only response.
    """
    company_code = _verify_tenant_access(company_code, current_user)
    connection = None
    if connection_id > 0:
        connection = await _require_connection_access(
            db,
            connection_id=connection_id,
            current_user=current_user,
        )
    import json as _json
    from knowledge_base.storage.artifact_store import load_kb_artifact

    row = await load_kb_artifact(db, company_code, connection_id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No KB artifact found for company '{company_code}'. Run /kb/run-full-pipeline first.",
        )

    if not row.graph_data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Graph data not available for this company. Re-run the full pipeline.",
        )

    try:
        graph = _json.loads(row.graph_data)
    except (ValueError, TypeError) as exc:
        logger.exception("kb_get_graph: failed to parse graph_data for company=%s", company_code)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Graph data is corrupt. Re-run the full pipeline.",
        )
    if not isinstance(graph, dict):
        logger.error("kb_get_graph: graph_data is not an object for company=%s", company_code)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Graph data is corrupt. Re-run the full pipeline.",
        )

    if not include_diagram:
        return graph

    from sqlalchemy import select

    from knowledge_base.governance.constants import ApprovalStatus, GovernanceState
    from knowledge_base.graph.diagram_payload import build_database_diagram_payload
    from knowledge_base.storage.artifact_store import load_kb_records_db
    from models import KBKnowledgeEntity, KBKnowledgeRelationship, KBKnowledgeRule

    def _current_approved(model):
        return (
            select(model)
            .where(
                model.company_code == company_code,
                model.connection_id == connection_id,
                model.is_current == 1,
                model.approval_status == ApprovalStatus.APPROVED.value,
                model.governance_state == GovernanceState.APPROVED.value,
            )
            .order_by(model.record_key)
        )

    entity_result = await db.execute(_current_approved(KBKnowledgeEntity))
    relationship_result = await db.execute(_current_approved(KBKnowledgeRelationship))
    rule_result = await db.execute(_current_approved(KBKnowledgeRule))
    kb_records = await load_kb_records_db(db, company_code, connection_id)

    source = {
        "company_code": company_code,
        "connection_id": connection_id,
        "connection_name": getattr(connection, "connection_name", None),
        "database_name": getattr(connection, "database", None),
        "database_type": getattr(connection, "type", None),
        "schema_name": getattr(connection, "schema_name", None),
        "graph_version": getattr(row, "graph_version", None) or graph.get("graph_version"),
        "graph_checksum": getattr(row, "graph_checksum", None) or graph.get("graph_checksum"),
        "pipeline_status": getattr(row, "pipeline_status", None),
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }
    response = dict(graph)
    response["diagram"] = build_database_diagram_payload(
        graph=graph,
        entities=entity_result.scalars().all(),
        relationships=relationship_result.scalars().all(),
        rules=rule_result.scalars().all(),
        kb_records=kb_records,
        source=source,
    )
    return response


@router.get("/graph/tables")
async def kb_get_graph_tables(
    company_code: str = Query(..., description="Company code used when the pipeline was run"),
    connection_id: int = Query(default=0),
    page: int = Query(1, ge=1, description="1-based page number"),
    page_size: int = Query(20, ge=1, le=200, description="Tables per page"),
    search: Optional[str] = Query(None, description="Case-insensitive substring filter on table name"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Paginated list of tables from the knowledge graph.

    Returns table name, type, join_count, neighbour_tables, and basic metadata.
    Use this to build a table picker UI before fetching joins for a specific table.
    """
    company_code = _verify_tenant_access(company_code, current_user)
    await _maybe_require_connection_access(db, connection_id, current_user)
    import json as _json
    from knowledge_base.storage.artifact_store import load_kb_artifact

    row = await load_kb_artifact(db, company_code, connection_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"No KB artifact found for company '{company_code}'.")
    if not row.graph_data:
        raise HTTPException(status_code=404, detail="Graph data not available. Re-run the full pipeline.")

    try:
        graph = _json.loads(row.graph_data)
    except (ValueError, TypeError):
        raise HTTPException(status_code=500, detail="Graph data is corrupt.")

    tables_dict: dict = graph.get("tables", {})

    # Build flat list with just the fields useful for a table picker
    table_list = [
        {
            "table_name":       name,
            "table_type":       meta.get("table_type", "unknown"),
            "join_count":       meta.get("join_count", 0),
            "neighbour_tables": meta.get("neighbour_tables", []),
            "has_status_column": meta.get("has_status_column", False),
            "has_time_columns":  meta.get("has_time_columns", False),
            "confidence":        meta.get("confidence", 0.0),
            "embedding_text":    meta.get("embedding_text", ""),
        }
        for name, meta in tables_dict.items()
    ]

    # Optional search filter
    if search:
        search_lower = search.strip().lower()
        table_list = [t for t in table_list if search_lower in t["table_name"].lower()]

    # Sort by join_count descending (most connected tables first), then alphabetically as tiebreaker
    table_list.sort(key=lambda t: (-t["join_count"], t["table_name"]))

    total = len(table_list)
    start = (page - 1) * page_size
    end = start + page_size
    page_items = table_list[start:end]

    return {
        "company_code":  company_code,
        "connection_id": connection_id,
        "total":         total,
        "page":          page,
        "page_size":     page_size,
        "has_more":      end < total,
        "tables":        page_items,
    }


@router.get("/graph/tables/{table_name}/joins")
async def kb_get_table_joins(
    table_name: str,
    company_code: str = Query(..., description="Company code used when the pipeline was run"),
    connection_id: int = Query(default=0),
    direction: str = Query("outgoing", description="outgoing | incoming | both"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Returns all joins for a specific table from the knowledge graph.

    direction=outgoing  — joins where this table is the left (source) side
    direction=incoming  — joins where this table is the right (target) side
    direction=both      — all joins touching this table

    Each join entry includes join_id, join_sql, join_type, edge_type, confidence,
    weight, and is_best_for_pair — everything needed to render the graph edges.
    """
    company_code = _verify_tenant_access(company_code, current_user)
    await _maybe_require_connection_access(db, connection_id, current_user)
    import json as _json
    from knowledge_base.storage.artifact_store import load_kb_artifact

    row = await load_kb_artifact(db, company_code, connection_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"No KB artifact found for company '{company_code}'.")
    if not row.graph_data:
        raise HTTPException(status_code=404, detail="Graph data not available. Re-run the full pipeline.")

    try:
        graph = _json.loads(row.graph_data)
    except (ValueError, TypeError):
        raise HTTPException(status_code=500, detail="Graph data is corrupt.")

    tables_dict: dict = graph.get("tables", {})
    if table_name not in tables_dict:
        raise HTTPException(status_code=404, detail=f"Table '{table_name}' not found in graph.")

    table_meta = tables_dict[table_name]
    all_joins: list = graph.get("joins", [])

    # Build a fast lookup by join_id
    joins_by_id = {j["join_id"]: j for j in all_joins}

    outgoing_ids: list = table_meta.get("joins_as_left", [])
    incoming_ids: list = table_meta.get("joins_as_right", [])

    def _resolve(ids: list) -> list:
        return [joins_by_id[jid] for jid in ids if jid in joins_by_id]

    if direction == "outgoing":
        joins_result = _resolve(outgoing_ids)
    elif direction == "incoming":
        joins_result = _resolve(incoming_ids)
    else:  # both
        seen = set()
        joins_result = []
        for j in _resolve(outgoing_ids) + _resolve(incoming_ids):
            if j["join_id"] not in seen:
                seen.add(j["join_id"])
                joins_result.append(j)

    return {
        "company_code":   company_code,
        "connection_id":  connection_id,
        "table_name":     table_name,
        "direction":      direction,
        "join_count":     len(joins_result),
        "joins":          joins_result,
    }


@router.get("/download")
async def kb_download_artifact(
    company_code: str = Query(..., description="Company code used when the pipeline was run"),
    connection_id: int = Query(default=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Download the full KB artifact as a JSON file.

    Returns a single JSON file containing kb_records, graph_data, issues_log, and pipeline metadata.
    """
    import io
    import json as _json
    from fastapi.responses import StreamingResponse
    from knowledge_base.storage.artifact_store import load_kb_artifact

    company_code = _verify_tenant_access(company_code, current_user)
    await _maybe_require_connection_access(db, connection_id, current_user)

    row = await load_kb_artifact(db, company_code, connection_id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No KB artifact found for company '{company_code}'. Run /kb/run-full-pipeline first.",
        )

    def _parse(col, fallback):
        if not col:
            return fallback
        try:
            return _json.loads(col)
        except (ValueError, TypeError):
            return fallback

    bundle = {
        "meta": {
            "company_code":    company_code,
            "connection_id":   connection_id,
            "pipeline_status": row.pipeline_status,
            "record_count":    row.record_count,
            "updated_at":      row.updated_at.isoformat() if row.updated_at else None,
        },
        "kb_records": _parse(row.kb_records, []),
        "graph_data": _parse(row.graph_data, {}),
        "issues_log": _parse(row.issues_log, {}),
    }

    filename = f"kb_output_{company_code}_{connection_id}.json"
    content = _json.dumps(bundle, indent=2, default=str)

    return StreamingResponse(
        io.BytesIO(content.encode("utf-8")),
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# 5. KB Search — per-dimension top-K retrieval
# ---------------------------------------------------------------------------

async def _load_kb_records_for_user(company_id: str) -> List[Dict[str, Any]]:
    """Load KB records from DB for the given company."""
    from knowledge_base.storage.artifact_store import load_kb_records_db
    from config.database import db_manager
    async with db_manager.SessionLocal() as _db:
        return await load_kb_records_db(_db, company_id)


def _build_structural_indexes(
    records: List[Dict[str, Any]],
) -> tuple[Dict[str, List], Dict[str, List]]:
    """Build table→columns and table→joins lookup indexes."""
    from collections import defaultdict
    table_to_columns: Dict[str, List] = defaultdict(list)
    table_to_joins: Dict[str, List] = defaultdict(list)

    for r in records:
        rtype = r.get("type")
        if rtype == "column":
            table_to_columns[r.get("table", "").lower()].append(r)
        elif rtype == "join":
            for tbl in [r.get("left_table", ""), r.get("right_table", "")]:
                if tbl:
                    table_to_joins[tbl.lower()].append(r)

    return dict(table_to_columns), dict(table_to_joins)


def _semantic_top_k(
    records: List[Dict[str, Any]],
    record_type: str,
    query_lower: str,
    top_k: int,
) -> List[Dict[str, Any]]:
    """
    Simple keyword-based semantic ranking (no Gemini needed for demo).
    Scores each record's embedding_text by word overlap with the query.
    Falls back to confidence sort when no query words match.
    """
    candidates = [r for r in records if r.get("type") == record_type]
    if not candidates:
        return []

    query_words = set(query_lower.split())

    def _score(record: Dict[str, Any]) -> float:
        text = (record.get("embedding_text") or "").lower()
        overlap = sum(1 for w in query_words if w in text)
        confidence = float(record.get("confidence", 0.5))
        return overlap * 10 + confidence  # overlap dominates, confidence breaks ties

    ranked = sorted(candidates, key=_score, reverse=True)
    return ranked[:top_k]


@router.post("/search")
async def kb_search(
    request: KBSearchRequest,
    current_user: User = Depends(get_current_user),
):
    """
    Query the built KB and return top-K results per knowledge dimension.

    Returns separate sections for:
      tables, columns, joins, metrics, kpis, constraints,
      derived_logic, business_rules, role_mappings, flows

    For tables: returns all tables ranked by query relevance.
    For columns/joins: returns all columns and joins belonging to the top tables.
    For all other dimensions: returns top-K by semantic relevance to the query.
    """
    records = await _load_kb_records_for_user(str(current_user.company_id))
    if not records:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No KB found for this company. Run POST /kb/build-agent1 or GET /kb/run-full-pipeline first.",
        )

    query_lower = request.query.lower()
    top_k = max(1, min(request.top_k, 20))  # clamp 1–20

    table_to_columns, table_to_joins = _build_structural_indexes(records)

    # --- Tables: semantic rank ---
    top_tables = _semantic_top_k(records, "table", query_lower, top_k)
    top_table_names = {t.get("table_name", "").lower() for t in top_tables}

    # --- Columns: all columns belonging to top tables ---
    columns: List[Dict[str, Any]] = []
    for tname in top_table_names:
        columns.extend(table_to_columns.get(tname, []))
    # Also include any columns that score well semantically
    extra_cols = _semantic_top_k(records, "column", query_lower, top_k)
    seen_col_ids = {c.get("column_id") for c in columns}
    for c in extra_cols:
        if c.get("column_id") not in seen_col_ids:
            columns.append(c)
            seen_col_ids.add(c.get("column_id"))

    # --- Joins: all joins involving top tables ---
    joins: List[Dict[str, Any]] = []
    seen_join_ids: set = set()
    for tname in top_table_names:
        for j in table_to_joins.get(tname, []):
            jid = j.get("column_pair_id") or id(j)
            if jid not in seen_join_ids:
                joins.append(j)
                seen_join_ids.add(jid)

    return {
        "query": request.query,
        "top_k": top_k,
        "total_kb_records": len(records),
        "results": {
            "tables":         top_tables,
            "columns":        columns[:top_k * 3],  # allow more columns than top_k
            "joins":          joins,
            "metrics":        _semantic_top_k(records, "metric",        query_lower, top_k),
            "kpis":           _semantic_top_k(records, "kpi",           query_lower, top_k),
            "constraints":    _semantic_top_k(records, "constraint",    query_lower, top_k),
            "derived_logic":  _semantic_top_k(records, "derived_logic", query_lower, top_k),
            "business_rules": _semantic_top_k(records, "business_rule", query_lower, top_k),
            "role_mappings":  _semantic_top_k(records, "role_mapping",  query_lower, top_k),
            "flows":          _semantic_top_k(records, "flow",          query_lower, top_k),
        },
    }


# ---------------------------------------------------------------------------
# KB pipeline agent labels (used by run-full-pipeline SSE stream)
# ---------------------------------------------------------------------------

_KB_AGENT_LABELS = {
    "agent0":                 "Detecting database capabilities",
    "agent1":                 "Extracting table metadata",
    "agent2":                 "Analyzing column intelligence",
    "agent3":                 "Inferring table relationships",
    "graph_builder_temp":     "Building schema graph",
    "table_recommendations":  "Generating table recommendations",
    "agent4":                 "Extracting constraints",
    "agent5":                 "Identifying metrics",
    "agent6":                 "Analyzing derived logic",
    "agent7":                 "Extracting business rules",
    "agent8":                 "Mapping role assignments",
    "agent9":                 "Mapping user flows",
    "agent10":                "Identifying KPIs",
    "agent12":                "Validating knowledge base",
    "graph_persist_final":    "Persisting schema graph",
    "kb_persist_final":       "Storing knowledge base records",
    "gemini_embed":           "Generating embeddings",
    "qdrant_upsert":          "Storing vectors",
}

# ---------------------------------------------------------------------------
# Pipeline progress store (in-memory, per company_code)
# ---------------------------------------------------------------------------

# Total event count for a full pipeline run:
#   7 phase events (start+complete ddl, start+complete ddl_clean, start+complete sop, start pipeline)
# + 17 nodes × 2 (agent_start + agent_complete)
# + 2 post-pipeline events (phase_start qdrant_store, pipeline_complete)
# = 43
_KB_PIPELINE_TOTAL_STEPS = 43

# Per-event percentage checkpoints: (event_type, agent_name) → 0-100
# Parallel agents 4-9 all start at 44%; each completion adds ~3%.
_KB_STAGE_PERCENT: Dict[tuple, int] = {
    ("phase_start",    "ddl_load"):               2,
    ("phase_complete", "ddl_load"):               4,
    ("phase_start",    "ddl_clean"):              4,
    ("phase_complete", "ddl_clean"):              6,
    ("phase_start",    "sop_load"):               7,
    ("phase_complete", "sop_load"):              10,
    ("phase_start",    "pipeline"):              11,
    ("agent_start",    "agent0"):                12,
    ("agent_complete", "agent0"):                16,
    ("agent_start",    "agent1"):                17,
    ("agent_complete", "agent1"):                23,
    ("agent_start",    "agent2"):                24,
    ("agent_complete", "agent2"):                30,
    ("agent_start",    "agent3"):                31,
    ("agent_complete", "agent3"):                37,
    ("agent_start",    "graph_builder_temp"):    38,
    ("agent_complete", "graph_builder_temp"):    41,
    ("agent_start",    "table_recommendations"): 42,
    ("agent_complete", "table_recommendations"): 44,
    ("agent_start",    "agent4"):                44,
    ("agent_complete", "agent4"):                47,
    ("agent_start",    "agent5"):                44,
    ("agent_complete", "agent5"):                50,
    ("agent_start",    "agent6"):                44,
    ("agent_complete", "agent6"):                53,
    ("agent_start",    "agent7"):                44,
    ("agent_complete", "agent7"):                56,
    ("agent_start",    "agent8"):                44,
    ("agent_complete", "agent8"):                59,
    ("agent_start",    "agent9"):                44,
    ("agent_complete", "agent9"):                62,
    ("agent_start",    "agent10"):               63,
    ("agent_complete", "agent10"):               70,
    ("agent_start",    "agent12"):               71,
    ("agent_complete", "agent12"):               77,
    ("agent_start",    "graph_persist_final"):   78,
    ("agent_complete", "graph_persist_final"):   82,
    ("agent_start",    "kb_persist_final"):      83,
    ("agent_complete", "kb_persist_final"):      88,
    ("phase_start",    "qdrant_store"):          89,
    ("pipeline_complete", "pipeline"):          100,
    ("error",          "pipeline"):             100,
}

# Sub-percent ranges for the qdrant_store phase (94 → 100).
# Both phases run sequentially: Gemini embedding then Qdrant upsert. Per-batch
# agent_progress events get interpolated within each agent's range so the bar
# advances smoothly instead of jumping 93→100.
_KB_AGENT_SUBPERCENT_RANGES: Dict[str, tuple] = {
    "gemini_embed":  (94, 97),
    "qdrant_upsert": (97, 100),
}

# In-memory progress state keyed by company_code.
# Fields: status, step, total_steps, percent, event, agent, label,
#         connection_id, started_at, updated_at, completed_at, total_records
_pipeline_progress: Dict[str, Dict[str, Any]] = {}


async def _notify_kb_ready(company_code: str, user: Any, total_records: int) -> None:
    """Store completion metadata in _pipeline_progress and fire a completion email.

    Called as asyncio.create_task() after the pipeline_complete SSE event so it
    never blocks the stream. All failures are logged and swallowed.
    """
    completed_at_dt = datetime.utcnow()
    completed_at = completed_at_dt.isoformat()
    if company_code in _pipeline_progress:
        _pipeline_progress[company_code]["completed_at"] = completed_at
        _pipeline_progress[company_code]["total_records"] = total_records

    connection_id = _pipeline_progress.get(company_code, {}).get("connection_id") or 0
    async with db_manager.SessionLocal() as _db:
        await upsert_pipeline_progress(
            _db, company_code, connection_id,
            status="complete",
            percent=100,
            step=_KB_PIPELINE_TOTAL_STEPS,
            completed_at=completed_at_dt,
        )

    recipient = (
        getattr(user, "notification_email", None)
        or getattr(user, "email", None)
    )
    if not recipient:
        logger.info("[KB] No notification email for user %s — skipping email", getattr(user, "id", "?"))
        return

    user_name = getattr(user, "name", None) or getattr(user, "username", None) or "there"

    try:
        from services.email import send_kb_ready_email
        await send_kb_ready_email(
            recipient_email=recipient,
            user_name=user_name,
            total_records=total_records,
        )
    except Exception as e:
        logger.warning("[KB] Email notification failed (non-fatal): %s", e)


async def _persist_failed_status(company_code: str, connection_id: Optional[int]) -> None:
    progress = _pipeline_progress.get(company_code, {})
    try:
        async with db_manager.SessionLocal() as _db:
            await upsert_pipeline_progress(
                _db, company_code, connection_id or 0,
                status="failed",
                percent=progress.get("percent", 0),
                step=progress.get("step", 0),
            )
    except Exception as e:
        logger.warning("[KB] Failed to persist pipeline failure to DB: %s", e)


# ---------------------------------------------------------------------------
# 6. Store KB records in Qdrant
# ---------------------------------------------------------------------------

@router.post("/store-in-qdrant")
async def store_kb_in_qdrant(
    company_code: str = Query(..., description="Company code to scope KB records (e.g. MAVEN)"),
    connection_id: int = Query(..., description="Connection ID for connection-scoped KB storage"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Stores KB records from the last pipeline run into Qdrant vector database.

    Reads KB records from the database, embeds each record's embeddingtext,
    and stores in Qdrant with standardized metadata payload for efficient filtering.
    """
    company_code = _verify_tenant_access(company_code, current_user)
    await _require_connection_access(
        db,
        connection_id=connection_id,
        current_user=current_user,
        write=True,
    )
    from knowledge_base.storage.qdrant_kb_store import get_kb_collection_name, store_kb_records
    from knowledge_base.storage.artifact_store import load_kb_records_db

    try:
        async with db_manager.SessionLocal() as _db:
            records = await load_kb_records_db(_db, company_code, connection_id)

        if not records:
            return {
                "status": "error",
                "error": f"No KB artifact found for company_code={company_code} connection_id={connection_id}",
                "message": "Run /kb/run-full-pipeline first to build the knowledge base",
            }

        logger.info(f"Storing {len(records)} KB records in Qdrant...")

        result = await store_kb_records(
            records,
            company_code=company_code,
            connection_id=connection_id,
        )

        result.update({
            "status": "success" if result["failed_records"] == 0 else "partial",
            "collection_name": get_kb_collection_name(company_code, connection_id),
            "vector_size": 768,
            "embedding_model": "gemini-embedding-001",
        })

        return result

    except Exception as e:
        logger.exception("Failed to store KB records in Qdrant")
        return {
            "status": "error",
            "error": str(e),
            "traceback": str(e.__traceback__),
        }


# ---------------------------------------------------------------------------
# 7. Semantic search over Qdrant (GET variant)
# ---------------------------------------------------------------------------

@router.get("/search")
async def search_kb_qdrant(
    query: str = Query(..., description="Search query"),
    connection_id: int = Query(..., description="Connection ID to scope KB search"),
    top_k: int = Query(5, description="Number of results to return"),
    record_type: str = Query(None, description="Optional filter by record type (table, column, join, constraint, metric, etc.)"),
    table: str = Query(None, description="Optional filter by table name"),
    confidence_min: float = Query(0.0, description="Minimum confidence threshold (0.0-1.0)"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Searches KB records stored in Qdrant via semantic similarity with metadata filtering.

    Multi-level filtering:
    1. Filter by record_type (knowledge type)
    2. Filter by table name
    3. Filter by minimum confidence
    4. Search by semantic similarity on embeddingtext
    5. Return top-K results ranked by confidence * similarity_score
    """
    from knowledge_base.storage.qdrant_kb_store import search_kb_records

    try:
        company_code = str(current_user.company_id)
        await _require_connection_access(
            db,
            connection_id=connection_id,
            current_user=current_user,
            write=False,
        )
        if not query.strip():
            return {"status": "error", "error": "Query cannot be empty"}

        logger.info(f"Searching KB: query='{query}', type={record_type}, table={table}, confidence_min={confidence_min}")

        filters = {}
        if table:
            filters["table"] = table
        if confidence_min > 0.0:
            filters["confidence_min"] = confidence_min
        filters["connection_id"] = connection_id
        filters["status"] = "accepted"

        results = await search_kb_records(
            query=query,
            company_code=company_code,
            connection_id=connection_id,
            top_k=top_k,
            record_type=record_type,
            filters=filters if filters else None,
        )

        return {
            "status": "success",
            "query": query,
            "filters": {
                "record_type": record_type,
                "table": table,
                "confidence_min": confidence_min,
            },
            "results": results,
            "total_results": len(results),
        }

    except Exception as e:
        logger.exception("KB search failed")
        return {
            "status": "error",
            "error": str(e),
            "traceback": str(e.__traceback__),
        }


# ---------------------------------------------------------------------------
# 8. Qdrant collection stats
# ---------------------------------------------------------------------------

@router.get("/collection-stats")
async def get_kb_stats(
    company_code: str = Query(..., description="Company code (e.g. MAVEN)"),
    connection_id: int = Query(..., description="Connection ID for connection-scoped KB collection"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Returns statistics about the KB Qdrant collection for a company+connection.
    """
    from knowledge_base.storage.qdrant_kb_store import get_kb_collection_stats

    try:
        company_code = _verify_tenant_access(company_code, current_user)
        await _require_connection_access(
            db,
            connection_id=connection_id,
            current_user=current_user,
            write=False,
        )
        stats = await get_kb_collection_stats(company_code, connection_id)

        if "error" in stats:
            return {"status": "error", "error": stats["error"]}

        stats.update({
            "status": "success",
            "company_code": company_code,
            "vector_size": 768,
            "distance_metric": "cosine",
            "embedding_model": "gemini-embedding-001",
        })

        return stats

    except Exception as e:
        logger.exception("Failed to get KB collection stats")
        return {
            "status": "error",
            "error": str(e),
            "traceback": str(e.__traceback__),
        }


# ---------------------------------------------------------------------------
# 9. Store + verify Qdrant storage
# ---------------------------------------------------------------------------

@router.post("/store-and-verify")
async def store_and_verify_kb(
    company_code: str = Query(..., description="Company code to scope KB records (e.g. MAVEN)"),
    connection_id: int = Query(..., description="Connection ID for connection-scoped KB storage"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Complete workflow: Store KB records in Qdrant and verify storage.

    Steps:
    1. Load records from DB
    2. Embed and store in Qdrant
    3. Verify storage with collection stats
    4. Return verification results
    """
    company_code = _verify_tenant_access(company_code, current_user)
    await _require_connection_access(
        db,
        connection_id=connection_id,
        current_user=current_user,
        write=True,
    )
    from knowledge_base.storage.qdrant_kb_store import (
        get_kb_collection_name,
        get_kb_collection_stats,
        store_kb_records,
    )
    from knowledge_base.storage.artifact_store import load_kb_records_db

    try:
        async with db_manager.SessionLocal() as _db:
            records = await load_kb_records_db(_db, company_code, connection_id)

        if not records:
            return {
                "status": "error",
                "error": f"No KB artifact found for company_code={company_code} connection_id={connection_id}",
                "message": "Run /kb/run-full-pipeline first to build the knowledge base",
            }

        logger.info(f"Storing {len(records)} KB records in Qdrant...")

        store_result = await store_kb_records(
            records,
            company_code=company_code,
            connection_id=connection_id,
        )

        logger.info("Verifying Qdrant storage...")
        collection_stats = await get_kb_collection_stats(company_code, connection_id)

        verification = {
            "records_stored": store_result.get("stored_records", 0),
            "vectors_stored": collection_stats.get("vectors_count", 0),
            "storage_verified": store_result.get("stored_records", 0) == collection_stats.get("vectors_count", 0),
            "collection_name": get_kb_collection_name(company_code, connection_id),
            "vector_size": 768,
            "embedding_model": "gemini-embedding-001",
        }

        response = {
            "status": "success" if store_result.get("failed_records", 0) == 0 else "partial",
            "store_result": {
                "total_records": store_result.get("total_records"),
                "stored_records": store_result.get("stored_records"),
                "failed_records": store_result.get("failed_records"),
                "errors": store_result.get("errors", []),
            },
            "collection_stats": collection_stats,
            "verification": verification,
        }

        logger.info(f"Storage verification complete: {verification['storage_verified']}")
        return response

    except Exception as e:
        logger.exception("Failed to store and verify KB records")
        return {
            "status": "error",
            "error": str(e),
            "traceback": str(e.__traceback__),
        }


# ---------------------------------------------------------------------------
# 10. Verify Qdrant storage health
# ---------------------------------------------------------------------------

@router.get("/verify-storage")
async def verify_kb_storage(
    company_code: str = Query(..., description="Company code (e.g. MAVEN)"),
    connection_id: int = Query(..., description="Connection ID for connection-scoped KB collection"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Verify Qdrant storage status and return detailed statistics.
    """
    from knowledge_base.storage.qdrant_kb_store import get_kb_collection_stats

    try:
        company_code = _verify_tenant_access(company_code, current_user)
        await _require_connection_access(
            db,
            connection_id=connection_id,
            current_user=current_user,
            write=False,
        )
        stats = await get_kb_collection_stats(company_code, connection_id)

        if "error" in stats:
            return {"status": "error", "error": stats["error"]}

        points_count = stats.get("points_count", 0)
        vectors_count = stats.get("vectors_count", 0)

        is_healthy = points_count > 0 and vectors_count > 0 and points_count == vectors_count
        health_status = "green" if is_healthy else "yellow" if points_count > 0 else "red"

        return {
            "status": "success",
            "company_code": company_code,
            "collection_stats": stats,
            "storage_health": {
                "is_healthy": is_healthy,
                "points_count": points_count,
                "vectors_count": vectors_count,
                "status": health_status,
                "message": "Storage is healthy" if is_healthy else "Storage has issues",
            },
        }

    except Exception as e:
        logger.exception("Failed to verify KB storage")
        return {
            "status": "error",
            "error": str(e),
            "traceback": str(e.__traceback__),
        }


# ---------------------------------------------------------------------------
# 11. Test Qdrant search
# ---------------------------------------------------------------------------

@router.get("/test-search")
async def test_kb_search(
    query: str = Query("revenue", description="Search query"),
    top_k: int = Query(5, description="Number of results to return"),
    connection_id: int = Query(..., description="Connection ID to scope KB search"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Test KB search functionality with a sample query.
    """
    import time
    from knowledge_base.storage.qdrant_kb_store import search_kb_records

    try:
        company_code = str(current_user.company_id)
        await _require_connection_access(
            db,
            connection_id=connection_id,
            current_user=current_user,
            write=False,
        )
        logger.info(f"Testing KB search with query: '{query}'")

        start_time = time.time()
        results = await search_kb_records(
            query=query,
            company_code=company_code,
            connection_id=connection_id,
            top_k=top_k,
            filters={"connection_id": connection_id, "status": "accepted"},
        )
        search_time = time.time() - start_time

        return {
            "status": "success",
            "query": query,
            "results": results,
            "total_results": len(results),
            "search_time": round(search_time, 3),
            "message": f"Found {len(results)} results in {search_time:.3f}s",
        }

    except Exception as e:
        logger.exception("KB search test failed")
        return {
            "status": "error",
            "error": str(e),
            "traceback": str(e.__traceback__),
        }


# ---------------------------------------------------------------------------
# 12. Full pipeline — SSE streaming orchestrator
# ---------------------------------------------------------------------------

@router.get("/run-full-pipeline")
async def run_full_pipeline(
    request: Request,
    connection_id: Optional[int] = Query(None, description="Connection ID to fetch DDL from Redis schema cache"),
    force: bool = Query(False, description="Cancel any running pipeline and start fresh (use after confirming conflict dialog)"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Complete end-to-end orchestrator using LangGraph — streams SSE progress events.

    Emits one event per agent start/complete so the client stays engaged throughout
    the 3-10 minute run. The final event carries is_final=true with the full result
    JSON in the payload field.

    DDL is fetched from the Redis schema cache (connection_id required; falls back to local file).
    SOP is fetched by downloading CompanyConfigDocuments from their file_url (PDF/DOCX/YAML/TXT).
    """
    from config.settings import ENABLE_LEGACY_UNGOVERNED_KB_PIPELINE
    if not ENABLE_LEGACY_UNGOVERNED_KB_PIPELINE:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="This ungoverned KB pipeline is disabled. Use POST /kb/runs.",
        )
    company_code = str(current_user.company_id)
    user_id = current_user.id
    validated_connection = None
    if connection_id:
        validated_connection = await _require_connection_access(
            db,
            connection_id=connection_id,
            current_user=current_user,
            write=True,
        )

    async def event_generator():
        # Lifecycle: enrich the request log with company_code and track per-agent timings.
        # Access via request.state (closure) because ContextVar is not propagated into
        # async generators iterated by StreamingResponse outside the route handler task.
        from services.request_lifecycle_logger import LifecycleEvent as _LE_kb
        from datetime import timezone as _tz_kb, timedelta as _td_kb
        _lc_kb = getattr(request.state, "lifecycle", None)
        if _lc_kb and not _lc_kb.company_code:
            _lc_kb.company_code = company_code
        _agent_start_times: dict = {}  # agent_name → datetime when agent_start received

        # Guard: reject if pipeline is already running for this company.
        # Check in-memory dict first (fast), then fall back to DB (authoritative
        # across containers — the worker writes "running" to kb_pipeline_artifacts).
        _mem_running = _pipeline_progress.get(company_code, {}).get("status") == "running"
        if not _mem_running:
            try:
                from sqlalchemy import select as sa_select
                from models import KBPipelineArtifact
                from datetime import timedelta
                _stale_threshold = datetime.utcnow() - timedelta(minutes=30)
                _q = (
                    sa_select(KBPipelineArtifact)
                    .where(
                        KBPipelineArtifact.company_code == company_code,
                        KBPipelineArtifact.pipeline_status == "running",
                        KBPipelineArtifact.updated_at >= _stale_threshold,
                    )
                    .limit(1)
                )
                async with db_manager.SessionLocal() as _guard_db:
                    _guard_result = await _guard_db.execute(_q)
                    _mem_running = _guard_result.scalar_one_or_none() is not None
                # DB shows running — verify the worker Redis key still exists.
                # If it's absent the worker crashed/restarted and the DB status is stale.
                if _mem_running:
                    try:
                        from services.cache import redis_manager as _guard_rm
                        if _guard_rm.redis_client is not None:
                            _worker_alive = bool(await _guard_rm.redis_client.exists(
                                f"kb_pipeline_running:{company_code}"
                            ))
                            if not _worker_alive:
                                logger.warning(
                                    "kb/run-full-pipeline: DB shows 'running' but worker "
                                    "lock is absent — stale status, treating as not running "
                                    "for company=%s",
                                    company_code,
                                )
                                _mem_running = False
                    except Exception as _rce:
                        logger.debug(
                            "kb/run-full-pipeline: Redis worker-alive check failed "
                            "(trusting DB): %s", _rce
                        )
            except Exception as _guard_exc:
                logger.warning("kb run-full-pipeline: DB guard check failed (proceeding): %s", _guard_exc)

        if _mem_running:
            if not force:
                # Return a structured conflict event so the frontend can show a
                # "pipeline running — restart?" dialog instead of a generic error.
                _conflict_percent = _pipeline_progress.get(company_code, {}).get("percent", 0)
                try:
                    from sqlalchemy import select as sa_select
                    from models import KBPipelineArtifact as _KBPArt
                    async with db_manager.SessionLocal() as _cdb:
                        _art = (await _cdb.execute(
                            sa_select(_KBPArt)
                            .where(_KBPArt.company_code == company_code,
                                   _KBPArt.pipeline_status == "running")
                            .limit(1)
                        )).scalar_one_or_none()
                        if _art and (_art.pipeline_percent or 0) > _conflict_percent:
                            _conflict_percent = _art.pipeline_percent or 0
                except Exception:
                    pass
                _conflict_data = json.dumps({
                    "event": "conflict",
                    "agent": "pipeline",
                    "label": "Pipeline already running",
                    "status": "conflict",
                    "step": 0,
                    "total_steps": _KB_PIPELINE_TOTAL_STEPS,
                    "percent": _conflict_percent,
                    "message": f"A pipeline is already {_conflict_percent}% complete. Restart from scratch?",
                    "is_final": True,
                    "conflict": True,
                })
                yield f"data: {_conflict_data}\n\n"
                return
            else:
                # force=True: cancel the running pipeline and start fresh immediately.
                logger.info("[KB_RUN] force=True — cancelling running pipeline for company=%s", company_code)
                print(f"[KB_RUN] force=True — cancelling running pipeline for company={company_code}", flush=True)
                _cancel_pct = _pipeline_progress.get(company_code, {}).get("percent", 0)
                _cancel_step = _pipeline_progress.get(company_code, {}).get("step", 0)
                _cancel_now = datetime.utcnow()
                try:
                    from services.cache import redis_manager as _force_rm
                    if _force_rm.redis_client is not None:
                        await _force_rm.redis_client.set(
                            f"kb_cancel_requested:{company_code}", "1", ex=3600
                        )
                        await _force_rm.redis_client.delete(
                            f"kb_pipeline_lock:{company_code}",
                            f"kb_pipeline_running:{company_code}",
                        )
                except Exception:
                    pass
                try:
                    async with db_manager.SessionLocal() as _fdb:
                        await upsert_pipeline_progress(
                            _fdb, company_code, connection_id or 0,
                            status="cancelled", percent=_cancel_pct, step=_cancel_step,
                            completed_at=_cancel_now,
                        )
                except Exception:
                    pass
                _pipeline_progress.pop(company_code, None)
                # Brief pause to let the existing worker pick up the cancel flag.
                await asyncio.sleep(0.5)

        step_counter = [0]
        _dispatched = False  # True once the pipeline is safely in the worker
        _started_at_dt = datetime.utcnow()
        started_at = _started_at_dt.isoformat()

        # Clear any stale cancel flag before starting — covers the case where
        # pipeline-cancel was called with no worker alive (flag not consumed).
        try:
            from services.cache import redis_manager as _start_rm
            if _start_rm.redis_client is not None:
                await _start_rm.redis_client.delete(f"kb_cancel_requested:{company_code}")
        except Exception:
            pass

        _pipeline_progress[company_code] = {
            "status": "running",
            "step": 0,
            "total_steps": _KB_PIPELINE_TOTAL_STEPS,
            "percent": 0,
            "event": None,
            "agent": None,
            "label": None,
            "connection_id": connection_id,
            "started_at": started_at,
            "updated_at": started_at,
        }

        try:
            async with db_manager.SessionLocal() as _db:
                await upsert_pipeline_progress(
                    _db, company_code, connection_id or 0,
                    status="running", percent=0, step=0,
                    started_at=_started_at_dt,
                )
        except Exception as _persist_exc:
            logger.warning("[KB_RUN] Failed to persist initial 'running' status: %s", _persist_exc)

        def _emit(event: str, agent: str, label: str, status: str, **kwargs) -> str:
            step_counter[0] += 1
            # Honor a caller-supplied percent (e.g. interpolated sub-percent for
            # agent_progress events) over the static stage map.
            override_pct = kwargs.pop("percent", None)
            if override_pct is not None:
                pct = override_pct
            else:
                pct = _KB_STAGE_PERCENT.get(
                    (event, agent),
                    min(round(step_counter[0] / _KB_PIPELINE_TOTAL_STEPS * 100), 99),
                )
            is_final = kwargs.get("is_final", False)
            run_status = (
                "failed" if (is_final and status == "error") else
                "complete" if is_final else
                "running"
            )
            now_iso = datetime.utcnow().isoformat()
            update_fields: Dict[str, Any] = {
                "status": run_status,
                "step": step_counter[0],
                "percent": pct,
                "event": event,
                "agent": agent,
                "label": label,
                "updated_at": now_iso,
            }
            if run_status == "complete":
                update_fields["completed_at"] = now_iso
            _prog_entry = _pipeline_progress.get(company_code)
            if _prog_entry is not None:
                _prog_entry.update(update_fields)
            evt = KBPipelineEvent(
                step=step_counter[0],
                total_steps=_KB_PIPELINE_TOTAL_STEPS,
                event=event,
                agent=agent,
                label=label,
                status=status,
                percent=pct,
                **kwargs,
            )
            return f"data: {evt.model_dump_json()}\n\n"

        if connection_id and validated_connection:
            if str(getattr(validated_connection, "type", "") or "").lower() in {"excel", "gsheet"}:
                logger.info(
                    "[KB_RUN] File-source KB pipeline started for company=%s connection_id=%s",
                    company_code,
                    connection_id,
                )
                await upsert_pipeline_progress(
                    db, company_code, connection_id or 0,
                    status="running", percent=0, step=1,
                )
                yield _emit("phase_start", "file_source", "Loading detected file schema", "running")
                yield _emit("agent_start", "agent1", "Using detected tables", "running")
                try:
                    file_result = await _run_file_source_kb_pipeline(
                        db=db,
                        current_user=current_user,
                        connection=validated_connection,
                    )
                except ValueError as _fse:
                    logger.error("[FILE-KB] Pipeline failed: %s", _fse)
                    await upsert_pipeline_progress(
                        db, company_code, connection_id or 0,
                        status="failed", percent=0, step=1,
                    )
                    yield _emit("phase_complete", "pipeline", str(_fse), "error", is_final=True, percent=0)
                    return
                except Exception as _fse:
                    logger.exception("[FILE-KB] Pipeline unexpected error: %s", _fse)
                    await upsert_pipeline_progress(
                        db, company_code, connection_id or 0,
                        status="failed", percent=0, step=1,
                    )
                    yield _emit("phase_complete", "pipeline", "File-source KB pipeline failed unexpectedly.", "error", is_final=True, percent=0)
                    return
                yield _emit(
                    "agent_complete",
                    "agent1",
                    "Detected tables stored",
                    "complete",
                    records_count=file_result.get("execution_summary", {}).get("total_tables", 0),
                )
                yield _emit("agent_start", "agent2", "Using detected columns", "running")
                yield _emit(
                    "agent_complete",
                    "agent2",
                    "Detected columns stored",
                    "complete",
                    records_count=file_result.get("execution_summary", {}).get("total_columns", 0),
                )
                # Refresh table recommendations with the column annotations just stored
                try:
                    from services.table_recommendation_service import recommend_tables, refresh_connection_table_preferences
                    knowledgebase = file_result.get("knowledgebase", [])
                    recs, _ = await recommend_tables(
                        db,
                        user=current_user,
                        connection=validated_connection,
                        company_code=company_code,
                        table_annotations=[r for r in knowledgebase if r.get("type") == "table"],
                        column_annotations=[r for r in knowledgebase if r.get("type") == "column"],
                        relationship_annotations=[],
                    )
                    await refresh_connection_table_preferences(
                        db,
                        user=current_user,
                        connection=validated_connection,
                        company_code=company_code,
                        recommendations=recs,
                    )
                except Exception as _tre:
                    logger.warning("[FILE-KB] Table recommendations refresh failed (non-fatal): %s", _tre)

                yield _emit(
                    "phase_complete",
                    "pipeline",
                    "File-source KB pipeline complete",
                    "complete",
                    is_final=True,
                    payload=file_result,
                    percent=100,
                )
                return

        _pipeline_error = False  # True only on actual Exception, not GeneratorExit (client disconnect)
        try:
            from knowledge_base.kb_logger import get_kb_run_logger, close_kb_run_logger
            _kb_log = get_kb_run_logger(
                company_code=company_code,
                run_id=f"conn{connection_id or 0}",
            )
            _kb_log.info("SSE ROUTER START  company=%s  connection_id=%s  user_id=%s",
                         company_code, connection_id, user_id)

            ddl_content = ""
            sop_content = ""
            sop_parts = []
            sop_doc_hashes: dict = {}     # {filename: md5_hex} — one entry per document
            schema_fetch_error = None

            # ── Phase 1: Load DDL ─────────────────────────────────────────────
            logger.info("STEP 1/5 — DDL LOAD START  connection_id=%s", connection_id)
            yield _emit("phase_start", "ddl_load", "Loading DDL schema", "running")

            if connection_id:
                logger.info(f"[DDL] Redis source (connection_id={connection_id}, user_id={user_id})")
                try:
                    from services.schema_cache import get_cached_table_names, get_cached_table_schema
                    from nlsql.agent_core.tools import get_langchain_db, register_langchain_db

                    langchain_db = get_langchain_db(connection_id)
                    _conn = None
                    if langchain_db is None:
                        from models import Connection as _Conn
                        from sqlalchemy import select as _sa_select
                        from services.agent_connection_utils import ensure_connection_pool_and_langchain_db
                        _conn_res = await db.execute(
                            _sa_select(_Conn).where(_Conn.id == connection_id, _Conn.is_deleted == 0)
                        )
                        _conn = _conn_res.scalar_one_or_none()
                        if _conn:
                            langchain_db, _pool_err = await ensure_connection_pool_and_langchain_db(_conn)
                            if langchain_db:
                                register_langchain_db(connection_id, langchain_db)
                            elif _pool_err:
                                logger.warning(f"[DDL] Connection pool failed: {_pool_err}")
                    # Detect schema changes in the user's DB before reading from cache
                    if langchain_db is not None:
                        try:
                            from services.schema_cache import ensure_schema_fresh as _ensure_fresh
                            _fp_engine = (
                                getattr(langchain_db, "_engine", None)
                                or getattr(langchain_db, "engine", None)
                            )
                            if _fp_engine:
                                _fp_dialect = str(
                                    getattr(getattr(_fp_engine, "dialect", None), "name", "") or ""
                                ).lower()
                                _fp_db_type = "postgresql" if _fp_dialect == "postgresql" else "mysql"
                                _fp_schema = (
                                    getattr(langchain_db, "_schema", None)
                                    or getattr(langchain_db, "schema", None)
                                )
                                _schema_changed = await _ensure_fresh(
                                    connection_id, _fp_engine, _fp_db_type, _fp_schema, user_id
                                )
                                if _schema_changed:
                                    # langchain_db caches table names at construction time — evict
                                    # the stale object so get_cached_table_names rebuilds from live DB
                                    from nlsql.agent_core.tools import (
                                        invalidate_langchain_db_cache,
                                        register_langchain_db as _reg_ldb,
                                    )
                                    from services.agent_connection_utils import ensure_connection_pool_and_langchain_db as _epool
                                    logger.info("[DDL] Schema change detected — evicting stale langchain_db for connection %s", connection_id)
                                    invalidate_langchain_db_cache(connection_id=connection_id)
                                    if _conn is None:
                                        from models import Connection as _ConnModel
                                        from sqlalchemy import select as _sa_sel2
                                        _conn_res2 = await db.execute(
                                            _sa_sel2(_ConnModel).where(_ConnModel.id == connection_id, _ConnModel.is_deleted == 0)
                                        )
                                        _conn = _conn_res2.scalar_one_or_none()
                                    if _conn:
                                        _fresh_ldb, _fresh_err = await _epool(_conn)
                                        if _fresh_ldb:
                                            langchain_db = _fresh_ldb
                                            _reg_ldb(connection_id, _fresh_ldb)
                                            logger.info("[DDL] langchain_db recreated for connection %s", connection_id)
                                        elif _fresh_err:
                                            logger.warning("[DDL] Failed to recreate langchain_db: %s", _fresh_err)
                        except Exception as _fp_exc:
                            logger.warning("[DDL] Schema freshness check failed (non-fatal): %s", _fp_exc)

                    all_tables = await get_cached_table_names(connection_id, langchain_db, user_id)
                    if all_tables:
                        ddl_content = await get_cached_table_schema(
                            connection_id, all_tables, langchain_db, user_id
                        )
                        logger.info(f"[DDL] Loaded from DB/Redis: {len(all_tables)} tables, {len(ddl_content)} chars")
                        _ddl_has_create = "CREATE TABLE" in ddl_content.upper() if ddl_content else False
                        if not _ddl_has_create and ddl_content:
                            _conn_type = str(getattr(validated_connection, "type", "") or "").lower()
                            if _conn_type == "mongodb":
                                # Redis info-format is not SQL DDL; prefer bridged catalog stub DDL.
                                try:
                                    from knowledge_base.governance.mongo_schema_bridge import (
                                        ensure_snapshot_columns,
                                    )
                                    from knowledge_base.governance.schema_catalog import SchemaCatalog

                                    _snap = {
                                        "dialect": "mongodb",
                                        "tables": {},
                                        "foreign_keys": [],
                                    }
                                    # Prefer Stage 0 TableInfo when available on this connection.
                                    _t_rows = (
                                        await db.execute(
                                            sa_select(TableInfo).where(
                                                TableInfo.connection_id == connection_id
                                            )
                                        )
                                    ).scalars().all()
                                    for _tr in _t_rows:
                                        try:
                                            _si = json.loads(_tr.schema_info or "{}")
                                        except Exception:
                                            _si = {}
                                        _snap["tables"][_tr.table_name] = _si if isinstance(_si, dict) else {}
                                    if _snap["tables"]:
                                        _snap = ensure_snapshot_columns(_snap)
                                        ddl_content = SchemaCatalog.from_snapshot(
                                            _snap, dialect="mongodb"
                                        ).render_ddl_for_agents()
                                        _ddl_has_create = "CREATE TABLE" in ddl_content.upper()
                                        logger.info(
                                            "[DDL] Mongo bridged catalog DDL — chars=%d has_create=%s",
                                            len(ddl_content or ""),
                                            _ddl_has_create,
                                        )
                                except Exception as _mongo_ddl_exc:
                                    logger.warning(
                                        "[DDL] Mongo catalog DDL bridge failed (non-fatal): %s",
                                        _mongo_ddl_exc,
                                    )
                            else:
                                from services.schema_cache import info_format_to_ddl
                                _ldb_engine = (
                                    getattr(langchain_db, "_engine", None)
                                    or getattr(langchain_db, "engine", None)
                                ) if langchain_db else None
                                _ldb_dialect = str(
                                    getattr(getattr(_ldb_engine, "dialect", None), "name", "") or ""
                                ).lower() if _ldb_engine else ""
                                _info_dialect = "postgresql" if _ldb_dialect == "postgresql" else "mysql"
                                ddl_content = info_format_to_ddl(ddl_content, dialect=_info_dialect)
                                _ddl_has_create = "CREATE TABLE" in ddl_content.upper()
                                logger.info(
                                    "[DDL] Converted info-format to CREATE TABLE DDL — chars=%d has_create_table=%s",
                                    len(ddl_content), _ddl_has_create,
                                )
                        logger.info(
                            "[DDL] Redis content check — has_create_table=%s first_300_chars=%r",
                            _ddl_has_create,
                            ddl_content[:300] if ddl_content else "",
                        )
                    else:
                        logger.warning(f"[DDL] No tables found in database/cache for connection_id={connection_id}")
                        schema_fetch_error = f"No tables returned for connection_id={connection_id}"
                except Exception as e:
                    logger.warning(f"[DDL] Schema fetch failed: {e}")
                    schema_fetch_error = str(e)
            else:
                logger.info("[DDL] No connection_id — using local file")

            if not ddl_content and not connection_id:
                ddl_path = Path(__file__).parent.parent / "knowledge_base" / "inputs" / "ddl" / "mavenerp.txt"
                if ddl_path.exists():
                    with open(ddl_path, "r") as f:
                        ddl_content = f.read()
                    logger.info(f"[DDL] Loaded from local file: {len(ddl_content)} chars")
                    _ddl_has_create = "CREATE TABLE" in ddl_content.upper() if ddl_content else False
                    logger.info("[DDL] Local file content check — has_create_table=%s", _ddl_has_create)
                else:
                    logger.warning(f"[DDL] File not found at {ddl_path}")
            elif not ddl_content and connection_id:
                logger.warning(f"[DDL] No tables or schema found for connection_id={connection_id}. Proceeding with empty DDL.")

            ddl_label = f"DDL loaded — {len(ddl_content):,} chars" if ddl_content else "DDL not found — pipeline may produce no records"
            logger.info(
                "STEP 1/5 — DDL LOAD COMPLETE  len=%d  has_create_table=%s  preview=%r",
                len(ddl_content),
                "CREATE TABLE" in ddl_content.upper() if ddl_content else False,
                ddl_content[:400] if ddl_content else "",
            )
            yield _emit("phase_complete", "ddl_load", ddl_label, "done" if ddl_content else "error")

            # ── Phase 1.5: Clean DDL ──────────────────────────────────────────
            if ddl_content:
                logger.info("STEP 1.5 — DDL CLEAN START  input_chars=%d", len(ddl_content))
                yield _emit("phase_start", "ddl_clean", "Cleaning DDL — removing empty and irrelevant tables", "running")
                try:
                    from knowledge_base.utils.ddl_cleaner import clean_ddl as _clean_ddl
                    _clean_result = _clean_ddl(ddl_content)
                    ddl_content = _clean_result["cleaned_ddl"]
                    _clean_kept = _clean_result["kept_count"]
                    _clean_removed = _clean_result["removed_count"]
                    _clean_removed_list = _clean_result["removed_tables"]
                    logger.info(
                        "STEP 1.5 — DDL CLEAN COMPLETE  kept=%d removed=%d tables=%s",
                        _clean_kept, _clean_removed,
                        [r["table"] for r in _clean_removed_list],
                    )
                    _clean_label = f"DDL cleaned — {_clean_kept} tables kept, {_clean_removed} removed"
                    yield _emit(
                        "phase_complete", "ddl_clean", _clean_label, "done",
                        payload={
                            "kept_count": _clean_kept,
                            "removed_count": _clean_removed,
                            "removed_tables": _clean_removed_list,
                        },
                    )
                except Exception as _ce:
                    logger.warning("DDL clean step failed (non-fatal): %s", _ce)
                    yield _emit("phase_complete", "ddl_clean", "DDL clean skipped (error)", "warning")
            else:
                yield _emit("phase_complete", "ddl_clean", "DDL clean skipped — no DDL content", "skipped")

            # ── Phase 2: Load SOP ─────────────────────────────────────────────
            logger.info("STEP 2/5 — SOP LOAD START  company=%s", company_code)
            yield _emit("phase_start", "sop_load", "Loading SOP documents", "running")

            from services.document_context import _download_file_bytes
            from services.vector_db import extract_pdf, extract_docx, process_structured_schema
            from services.csv_to_markdown import csv_bytes_to_markdown
            from sqlalchemy import select as sa_select
            from sqlalchemy.orm import load_only as sa_load_only
            from models import CompanyConfigDocument, OrganizationOnboardingProfile, CompanyConfig

            def _extract_text_from_doc_bytes(filename: str, file_bytes: bytes) -> str:
                ext = Path(filename).suffix.lower()
                if ext == ".pdf":
                    return extract_pdf(file_bytes)
                elif ext in (".docx", ".doc"):
                    return extract_docx(file_bytes)
                elif ext in (".yaml", ".yml", ".json"):
                    chunks = process_structured_schema(file_bytes)
                    text = "\n\n".join(c["text"] for c in chunks if c.get("text"))
                    if not text:
                        text = file_bytes.decode("utf-8", errors="replace")
                    return text
                elif ext == ".csv":
                    return csv_bytes_to_markdown(file_bytes, filename)
                else:
                    return file_bytes.decode("utf-8", errors="replace")

            try:
                if db_manager.SessionLocal is None:
                    await db_manager.initialize_connection()

                async with db_manager.SessionLocal() as db_session:
                    docs_result = await db_session.execute(
                        sa_select(CompanyConfigDocument)
                        .options(sa_load_only(
                            CompanyConfigDocument.id,
                            CompanyConfigDocument.file_name,
                            CompanyConfigDocument.file_url,
                        ))
                        .where(CompanyConfigDocument.company_code == company_code)
                    )
                    documents = docs_result.scalars().all()

                    onboarding_result = await db_session.execute(
                        sa_select(OrganizationOnboardingProfile)
                        .options(sa_load_only(OrganizationOnboardingProfile.organization_description))
                        .where(OrganizationOnboardingProfile.company_code == company_code)
                    )
                    onboarding = onboarding_result.scalar_one_or_none()

                    config_result = await db_session.execute(
                        sa_select(CompanyConfig)
                        .options(sa_load_only(CompanyConfig.config_file_url))
                        .where(CompanyConfig.company_code == company_code)
                    )
                    config = config_result.scalar_one_or_none()

                docs_with_url = [d for d in documents if d.file_url]

                if onboarding and onboarding.organization_description:
                    desc = onboarding.organization_description.strip()
                    if desc:
                        sop_parts.append(f"--- Organization Description ---\n{desc}")

                for i, doc in enumerate(docs_with_url, 1):
                    fname = doc.file_name or doc.file_url.split("/")[-1] or f"document_{doc.id}"
                    logger.info(f"[SOP] [{i}/{len(docs_with_url)}] Downloading {fname}...")
                    try:
                        async def _fetch_and_extract(url: str, filename: str) -> str:
                            fb = await _download_file_bytes(url)
                            return await asyncio.to_thread(_extract_text_from_doc_bytes, filename, fb)

                        text = await asyncio.wait_for(
                            _fetch_and_extract(doc.file_url, fname),
                            timeout=20.0,
                        )
                        if text.strip():
                            import hashlib as _hl
                            sop_parts.append(f"--- {fname} ---\n{text.strip()}")
                            sop_doc_hashes[fname] = _hl.md5(text.strip().encode()).hexdigest()
                    except asyncio.TimeoutError:
                        logger.warning(f"[SOP] Timeout downloading {fname}")
                    except Exception as e:
                        logger.warning(f"[SOP] Failed to extract {fname}: {e}")

                if config and config.config_file_url and not sop_parts:
                    fname = config.config_file_url.split("/")[-1] or "company_config"
                    try:
                        file_bytes = await _download_file_bytes(config.config_file_url)
                        text = await asyncio.to_thread(_extract_text_from_doc_bytes, fname, file_bytes)
                        if text.strip():
                            sop_parts.append(f"--- {fname} ---\n{text.strip()}")
                    except Exception as e:
                        logger.warning(f"[SOP] Failed to extract config file: {e}")

                sop_content = "\n\n".join(sop_parts)

            except Exception as e:
                import traceback
                logger.warning(f"[SOP] DB loading failed: {e}\n{traceback.format_exc()}")
                sop_content = ""

            sop_label = f"SOP loaded — {len(sop_parts)} document(s)" if sop_parts else "No SOP found — pipeline runs without business context"
            logger.info(
                "STEP 2/5 — SOP LOAD COMPLETE  docs=%d  total_sop_len=%d",
                len(sop_parts), len(sop_content),
            )
            yield _emit("phase_complete", "sop_load", sop_label, "done")

            # Check for first fresh run with empty schema and empty SOP
            if not ddl_content.strip() and not sop_content.strip():
                has_previous_records = False
                has_previous_sop = False
                try:
                    from knowledge_base.storage.qdrant_kb_store import (
                        get_kb_collection_name,
                        get_kb_collection_stats,
                        get_qdrant_client_async,
                    )
                    from qdrant_client.models import Filter, FieldCondition, MatchValue
                    _stats = await get_kb_collection_stats(company_code, connection_id)
                    if "error" not in _stats and _stats.get("points_count", 0) > 0:
                        has_previous_records = True
                        client = await get_qdrant_client_async()
                        collection_name = get_kb_collection_name(company_code, connection_id)
                        scroll_res = await client.scroll(
                            collection_name=collection_name,
                            scroll_filter=Filter(
                                must=[
                                    FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                                    FieldCondition(key="connection_id", match=MatchValue(value=str(connection_id))),
                                ],
                                must_not=[
                                    FieldCondition(key="type", match=MatchValue(value="table")),
                                    FieldCondition(key="type", match=MatchValue(value="column"))
                                ]
                            ),
                            limit=1
                        )
                        if scroll_res and scroll_res[0]:
                            has_previous_sop = True
                except Exception as _se:
                    logger.warning(f"Failed to check Qdrant stats/scroll: {_se}")

                if not has_previous_records or not has_previous_sop:
                    err_msg = "Database schema (DDL) is empty and no business context (SOP) documents are provided. Knowledge Base cannot be initialized."
                    if schema_fetch_error:
                        err_msg += f" (Introspection details: {schema_fetch_error})"
                    logger.error(f"[KB_CREATOR] Build failed: {err_msg}")
                    await upsert_pipeline_progress(
                        db, company_code, connection_id or 0,
                        status="failed", percent=0, step=1,
                    )
                    yield _emit("phase_complete", "pipeline", err_msg, "error", is_final=True, percent=0)
                    return

            # ── Phase 2.5: Doc Context Extraction ────────────────────────────────────
            yield _emit("phase_start", "doc_context", "Extracting structured schema context from documents", "running")
            print("[KB_CREATOR] Phase 2.5 — doc_context extraction starting")

            doc_context = None
            try:
                if sop_content and ddl_content:
                    from knowledge_base.doc_context_extractor import prepare_doc_context
                    from knowledge_base.utils.llm_provider import get_llm_lite
                    from knowledge_base.agents.agent1_tables import agent1a_table_parser

                    _tmp_state = agent1a_table_parser({"ddl": ddl_content, "sop": ""})
                    _table_names = {t["table_name"] for t in _tmp_state.get("tables", [])}
                    print(f"[KB_CREATOR] Phase 2.5 — {len(_table_names)} tables found in DDL for eligibility matching")

                    doc_context = await prepare_doc_context(
                        sop_content=sop_content,
                        table_names=_table_names,
                        llm=get_llm_lite(),
                    )
                else:
                    print("[KB_CREATOR] Phase 2.5 — skipped (no sop_content or ddl_content)")
            except Exception as _dce:
                logger.warning("[KB_CREATOR] Phase 2.5 doc_context extraction failed (non-fatal): %s", _dce)
                print(f"[KB_CREATOR] Phase 2.5 — FAILED (non-fatal): {_dce}")
                doc_context = None

            if doc_context:
                _dc_label = f"Doc context ready — {len(doc_context.relationships)} relationships, {len(doc_context.table_descriptions)} table descriptions from {doc_context.source_docs}"
                print(f"[KB_CREATOR] Phase 2.5 — {_dc_label}")
            else:
                _dc_label = "No structured schema context found in documents"
                print(f"[KB_CREATOR] Phase 2.5 — {_dc_label}")

            yield _emit("phase_complete", "doc_context", _dc_label, "done")

            # Serialize DocContext to a plain dict for JSON-safe Celery dispatch
            doc_context_data = None
            if doc_context:
                from dataclasses import asdict
                doc_context_data = asdict(doc_context)

            # ── Phase 3: Pipeline (dispatched to Celery worker) ───────────────
            #
            # The heavy 13-agent LangGraph pipeline now runs on a dedicated worker
            # container via RabbitMQ.  The worker publishes per-agent progress
            # events to a Redis pub/sub channel which we subscribe to here and
            # relay as SSE events.  The browser SSE experience is identical to the
            # previous in-process approach — the pipeline just no longer blocks
            # this container.
            yield _emit("phase_start", "pipeline", "Starting KB pipeline (Agents 0–10, 12)", "running")

            from services.cache import redis_manager
            from services.job_dispatcher import dispatch_kb_pipeline_build
            from services.kb_pipeline_pubsub import clear_kb_events, subscribe_kb_events

            # Wipe the replay list so a fresh run starts clean.
            await clear_kb_events(redis_manager.redis_client, company_code)

            # Clear any stale dispatch/worker Redis locks. The guard above confirmed
            # nothing is truly running (in-memory + DB returned not-running), so any
            # lingering lock keys are from a dead worker (crash, container restart,
            # or TTL not yet expired) and would silently block the new dispatch.
            if redis_manager.redis_client is not None:
                try:
                    await redis_manager.redis_client.delete(
                        f"kb_pipeline_lock:{company_code}",
                        f"kb_pipeline_running:{company_code}",
                    )
                except Exception:
                    pass

            # Subscribe BEFORE dispatching so we never miss the first event.
            _pubsub_gen = subscribe_kb_events(redis_manager.redis_client, company_code)

            # Off to the worker (or an inline asyncio task in dev mode).
            logger.info(
                "STEP 3/5 — PIPELINE DISPATCH  ddl_len=%d  sop_len=%d  has_create_table=%s  company=%s  connection_id=%s  doc_context=%s",
                len(ddl_content),
                len(sop_content),
                bool(ddl_content and "CREATE TABLE" in ddl_content.upper()),
                company_code,
                connection_id,
                f"{len(doc_context_data.get('relationships', []))} rels / {len(doc_context_data.get('table_descriptions', {}))} table descs" if doc_context_data else "None",
            )
            _dispatch_result = await dispatch_kb_pipeline_build(
                company_code=company_code,
                user_id=user_id,
                connection_id=connection_id,
                ddl_content=ddl_content,
                sop_content=sop_content,
                doc_context_data=doc_context_data,
                sop_doc_hashes=sop_doc_hashes or None,
            )
            if _dispatch_result.get("status") == "already_running":
                # Extremely unlikely after the stale-lock clear above, but handle it.
                logger.error(
                    "KB pipeline dispatch returned already_running despite lock cleanup "
                    "for company=%s — a concurrent dispatch raced us",
                    company_code,
                )
                yield _emit(
                    "error", "pipeline",
                    "Dispatch failed: another run started concurrently. Please try again.",
                    "error",
                    is_final=True,
                )
                return
            _dispatched = True  # Worker has the job — don't mark failed on disconnect

            logger.info("STEP 4/5 — WAITING FOR PIPELINE EVENTS (Redis pub/sub)")
            # Stream agent progress events from Redis.
            async for evt in _pubsub_gen:
                event_type = evt.get("event")
                agent_name = evt.get("agent", "")
                label = _KB_AGENT_LABELS.get(agent_name, agent_name)

                if event_type == "agent_start":
                    logger.info("AGENT START  agent=%s", agent_name)
                    if _lc_kb:
                        _agent_start_times[agent_name] = datetime.now(_tz_kb.utc)
                    yield _emit("agent_start", agent_name, label, "running")
                elif event_type == "agent_complete":
                    _elapsed_s = evt.get("elapsed") or 0
                    logger.info("AGENT COMPLETE  agent=%s  elapsed=%.3fs", agent_name, _elapsed_s)
                    if _lc_kb:
                        _agent_end_t = datetime.now(_tz_kb.utc)
                        _agent_start_t = _agent_start_times.pop(agent_name, None) or (
                            _agent_end_t - _td_kb(seconds=_elapsed_s)
                        )
                        _lc_kb.add_event(_LE_kb(
                            event_type="agent_node",
                            stage_name=agent_name,
                            start_time=_agent_start_t,
                            end_time=_agent_end_t,
                            output_data={
                                "elapsed_seconds": round(_elapsed_s, 3),
                                "percent": evt.get("percent", 0),
                                "label": label,
                            },
                        ))
                    yield _emit(
                        "agent_complete", agent_name, label, "done",
                        elapsed_seconds=evt.get("elapsed"),
                    )
                elif event_type == "agent_progress":
                    batch_done = evt.get("batch_done")
                    batch_total = evt.get("batch_total")
                    sub_pct = evt.get("percent")
                    if sub_pct is None:
                        rng = _KB_AGENT_SUBPERCENT_RANGES.get(agent_name)
                        if rng and batch_done and batch_total:
                            lo, hi = rng
                            ratio = min(batch_done, batch_total) / batch_total
                            sub_pct = min(lo + round(ratio * (hi - lo)), hi)
                    yield _emit(
                        "agent_progress", agent_name, label, "running",
                        batch_done=batch_done,
                        batch_total=batch_total,
                        percent=sub_pct,
                    )
                elif event_type == "hitl_required":
                    hitl_gate = evt.get("hitl_gate") or evt.get("gate", "")
                    hitl_run_id = evt.get("hitl_run_id") or evt.get("run_id", "")
                    logger.info(
                        "HITL REQUIRED  gate=%s  run_id=%s",
                        hitl_gate, hitl_run_id,
                    )
                    yield _emit(
                        "hitl_required",
                        evt.get("agent", "pipeline"),
                        evt.get("label", "Human input required"),
                        "waiting",
                        hitl_gate=hitl_gate,
                        hitl_run_id=hitl_run_id,
                    )
                    # NOT terminal — SSE stays open for pipeline resume
                elif event_type == "done":
                    record_count = evt.get("record_count", 0)
                    rejected_count = evt.get("rejected_count", 0)
                    total_time = evt.get("total_pipeline_seconds", 0)
                    halt_reason = evt.get("halt_reason")
                    logger.info(
                        "STEP 5/5 — PIPELINE DONE  records=%d  rejected=%d  time=%.2fs  halt_reason=%r",
                        record_count, rejected_count, total_time, halt_reason,
                    )
                    if _lc_kb:
                        _t_done = datetime.now(_tz_kb.utc)
                        _lc_kb.add_event(_LE_kb(
                            event_type="kb_pipeline",
                            stage_name="pipeline_complete",
                            start_time=_t_done,
                            end_time=_t_done,
                            output_data={
                                "record_count": record_count,
                                "rejected_count": rejected_count,
                                "total_pipeline_seconds": total_time,
                                "qdrant_stored": evt.get("qdrant_stored", 0),
                                "halt_reason": halt_reason,
                            },
                        ))
                    yield _emit(
                        "pipeline_complete", "pipeline",
                        f"Pipeline complete — {record_count} records accepted, {rejected_count} rejected",
                        "done",
                        records_count=record_count,
                        is_final=True,
                        payload={
                            "status": "success",
                            "records_summary": {
                                "accepted_records": record_count,
                                "rejected_records": rejected_count,
                                "validation_summary": evt.get("validation_summary", {}),
                            },
                            "execution_time": {"total_pipeline_seconds": total_time},
                            "qdrant_storage": {
                                "total_records_stored": evt.get("qdrant_stored", 0),
                                "failed_records": evt.get("qdrant_failed", 0),
                            },
                            "artifact_storage": {
                                "backend": "db:kb_pipeline_artifacts",
                                "company_code": company_code,
                                "connection_id": connection_id or 0,
                            },
                        },
                    )
                    break
                elif event_type == "keepalive":
                    yield ":\n\n"  # SSE comment — keeps proxy connection alive, invisible to browser
                elif event_type == "error":
                    err_msg = f"Pipeline failed: {evt.get('error', 'Unknown error')}"
                    logger.error("STEP 5/5 — PIPELINE ERROR  company=%s  error=%s", company_code, err_msg)
                    if _lc_kb:
                        _t_err = datetime.now(_tz_kb.utc)
                        _lc_kb.add_event(_LE_kb(
                            event_type="kb_pipeline",
                            stage_name="pipeline_error",
                            start_time=_t_err,
                            end_time=_t_err,
                            status="error",
                            error_message=err_msg,
                        ))
                    yield _emit("error", "pipeline", err_msg, "error", is_final=True)
                    break
                elif event_type == "cancelled":
                    _cancel_pct = evt.get("percent", 0)
                    logger.info("PIPELINE CANCELLED  company=%s  percent=%d%%", company_code, _cancel_pct)
                    if _lc_kb:
                        _t_cancel = datetime.now(_tz_kb.utc)
                        _lc_kb.add_event(_LE_kb(
                            event_type="kb_pipeline",
                            stage_name="pipeline_cancelled",
                            start_time=_t_cancel,
                            end_time=_t_cancel,
                            output_data={"cancelled_at_percent": _cancel_pct},
                        ))
                    yield _emit(
                        "cancelled", "pipeline",
                        f"Pipeline cancelled at {_cancel_pct}%",
                        "cancelled",
                        is_final=True,
                        percent=_cancel_pct,
                    )
                    break

        except Exception as e:
            _pipeline_error = True
            _kb_log.exception("SSE ROUTER EXCEPTION: %s", e)
            logger.exception("KB pipeline stream failed: %s", e)
            yield _emit("error", "pipeline", f"Unexpected error: {e}", "error", is_final=True)
        finally:
            _kb_log.info("SSE ROUTER END  company=%s  connection_id=%s", company_code, connection_id)
            close_kb_run_logger(_kb_log)
            _final_entry = _pipeline_progress.get(company_code)
            if _dispatched:
                # Worker owns the run. The SSE closed (client refresh/disconnect).
                # Drop in-memory so subsequent polls read the DB (worker's source of truth).
                _pipeline_progress.pop(company_code, None)
            elif _pipeline_error:
                # Genuine server-side exception before dispatch — mark failed.
                if _final_entry is not None and _final_entry.get("status") == "running":
                    _final_entry["status"] = "failed"
                    _final_entry["updated_at"] = datetime.utcnow().isoformat()
                    await _persist_failed_status(company_code, connection_id)
            # else: client disconnected (GeneratorExit) during the setup phase before
            # dispatch. Do NOT mark "failed" — the DB retains "running" from
            # _do_persist_start so completion-status shows "running" after refresh.
            # run_full_pipeline's Redis alive check clears any false conflict on retry.

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "X-Accel-Buffering": "no",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # Governance bypass prevention: warn callers that this endpoint
            # writes directly to Qdrant without Gate 1/2 human approval.
            # Use POST /kb/runs (governed pipeline) for production workflows.
            "X-Deprecated": "true",
            "X-Deprecation-Reason": (
                "GET /kb/run-full-pipeline writes directly to Qdrant bypassing "
                "Gate 1, Gate 2, and Final Review human-approval steps."
            ),
            "X-Use-Instead": "POST /kb/runs — governed pipeline with Gate 1/2 HITL approval",
        },
    )


# ---------------------------------------------------------------------------
# KB Run Logs — flush Redis worker logs + tail KB_run_logs.txt
# ---------------------------------------------------------------------------

@router.get("/logs")
async def get_kb_run_logs(
    company_code: Optional[str] = Query(None, description="Company code (defaults to your company)"),
    tail: int = Query(200, description="Return the last N lines of KB_run_logs.txt"),
    flush_redis: bool = Query(True, description="Import worker logs from Redis first"),
    current_user: User = Depends(get_current_user),
):
    """
    Return the last N lines of KB_run_logs.txt.

    When flush_redis=true (default) it first imports any lines published by
    the Celery worker container via Redis, so cross-container logs are visible
    even though the worker writes to its own filesystem.
    """
    import os as _os
    from knowledge_base.kb_logger import flush_redis_logs_to_file, LOG_FILE_PATH
    from services.cache import redis_manager

    _company = _verify_tenant_access(company_code or "", current_user)

    flushed = 0
    if flush_redis and redis_manager.redis_client:
        try:
            flushed = await flush_redis_logs_to_file(redis_manager.redis_client, _company)
        except Exception as _fe:
            logger.warning("[KB/logs] Redis flush failed (non-fatal): %s", _fe)

    lines: list = []
    if _os.path.exists(str(LOG_FILE_PATH)):
        try:
            with open(str(LOG_FILE_PATH), "r", encoding="utf-8", errors="replace") as _f:
                all_lines = _f.readlines()
            lines = [ln.rstrip("\n") for ln in all_lines[-tail:]]
        except Exception as _re:
            lines = [f"[ERROR reading log file: {_re}]"]
    else:
        lines = ["[KB_run_logs.txt does not exist yet — run the pipeline first]"]

    return {
        "log_file": str(LOG_FILE_PATH),
        "lines_returned": len(lines),
        "lines_flushed_from_redis": flushed,
        "company_code": _company,
        "log_lines": lines,
    }


# ---------------------------------------------------------------------------
# Pipeline progress & retry
# ---------------------------------------------------------------------------

def _parse_iso_ts(value: Any) -> Optional[datetime]:
    """Best-effort ISO-8601 → datetime, tolerant of a trailing 'Z'."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.rstrip("Z"))
    except ValueError:
        return None


def _pick_freshest_progress(
    in_mem: Optional[Dict[str, Any]],
    db: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Return whichever progress snapshot is most up-to-date.

    In-memory is richer (carries event/agent/label from the SSE router) but freezes
    once the SSE stream ends. DB is authoritative for percent/step but has no
    event/agent/label and uses a step counter that only counts agent callbacks
    (lower number than the SSE router's counter which also counts phase events).

    Decision rules:
    1. If only one source exists, use it.
    2. If pipeline is terminal (not running/retrying), DB is authoritative.
    3. While running: prefer in-memory when its percent >= DB percent — it has richer
       data and is live. Only fall back to DB when DB is strictly ahead on percent,
       meaning the SSE stream has fallen behind or died.
    """
    if in_mem is None:
        return db
    if db is None:
        return in_mem

    in_status = in_mem.get("status", "")
    db_status = db.get("status", "")

    # For terminal states the DB is the only reliable source
    if db_status not in ("running", "retrying") and in_status not in ("running", "retrying"):
        return db

    in_pct = in_mem.get("percent") or 0
    db_pct = db.get("percent") or 0

    # DB is strictly ahead → SSE stream has died or lagged, fall back to DB
    if db_pct > in_pct:
        return db

    # In-memory is at least as far ahead → prefer it (has event/agent/label)
    return in_mem


@router.get("/pipeline-status")
async def get_kb_pipeline_status(
    connection_id: Optional[int] = Query(None, description="Connection ID used when the pipeline was run"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Poll the current KB pipeline progress for the authenticated user's company.

    Pass the same connection_id used when running the pipeline to get the exact
    status for that (company_code, connection_id) combination. Status values:
      - "idle"     — no pipeline has run yet
      - "running"  — pipeline is currently executing
      - "complete" — last run finished successfully
      - "failed"   — last run encountered an error
    """
    company_code = str(current_user.company_id)
    await _maybe_require_connection_access(db, connection_id, current_user)

    in_mem_progress = _pipeline_progress.get(company_code)
    if in_mem_progress and connection_id is not None and in_mem_progress.get("connection_id") != connection_id:
        in_mem_progress = None
    if in_mem_progress:
        mem_conn_id = in_mem_progress.get("connection_id")
        if mem_conn_id and mem_conn_id > 0:
            if not await _user_can_access_connection(
                db,
                connection_id=int(mem_conn_id),
                current_user=current_user,
            ):
                in_mem_progress = None

    db_progress: Optional[Dict[str, Any]] = None
    try:
        async with db_manager.SessionLocal() as _db:
            from sqlalchemy import select as sa_select
            from models import KBPipelineArtifact
            query = sa_select(KBPipelineArtifact).where(
                KBPipelineArtifact.company_code == company_code
            )
            if connection_id is not None:
                query = query.where(KBPipelineArtifact.connection_id == connection_id)
            else:
                query = query.order_by(KBPipelineArtifact.updated_at.desc())
            result = await _db.execute(query.limit(1))
            artifact = result.scalar_one_or_none()
            if artifact and artifact.connection_id and artifact.connection_id > 0:
                if not await _user_can_access_connection(
                    db,
                    connection_id=int(artifact.connection_id),
                    current_user=current_user,
                ):
                    artifact = None
            if artifact:
                # "success" is written by upsert_kb_artifact — map it to the
                # canonical "complete" status expected by this endpoint.
                _STATUS_REMAP = {"success": "complete"}
                db_progress = {
                    "status": _STATUS_REMAP.get(artifact.pipeline_status, artifact.pipeline_status),
                    "step": artifact.pipeline_step,
                    "total_steps": _KB_PIPELINE_TOTAL_STEPS,
                    "percent": artifact.pipeline_percent or 0,
                    "event": None,
                    "agent": None,
                    "label": None,
                    "connection_id": artifact.connection_id,
                    "started_at": artifact.started_at.isoformat() + "Z" if artifact.started_at else None,
                    "updated_at": artifact.updated_at.isoformat() + "Z" if artifact.updated_at else None,
                }
    except Exception as e:
        logger.warning("[KB] pipeline-status DB lookup failed: %s", e)

    progress = _pick_freshest_progress(in_mem_progress, db_progress)

    if not progress:
        return {
            "status": "idle",
            "step": 0,
            "total_steps": _KB_PIPELINE_TOTAL_STEPS,
            "percent": 0,
            "event": None,
            "agent": None,
            "label": None,
            "connection_id": None,
            "started_at": None,
            "updated_at": None,
        }
    return progress


@router.get("/completion-status", response_model=KBCompletionStatus)
async def get_kb_completion_status(
    connection_id: Optional[int] = Query(None, description="Connection ID used when the pipeline was run"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Check whether the KB is ready for the authenticated user's company.

    Combines the in-memory pipeline progress with a live DB check against
    kb_pipeline_artifacts so the answer is correct even after a server restart.

    Intended for frontend polling to decide when to show the "KB is ready" banner.
    """
    from sqlalchemy import select as sa_select
    from models import KBPipelineArtifact

    company_code = str(current_user.company_id)
    await _maybe_require_connection_access(db, connection_id, current_user)

    # Check in-memory first; validate connection_id matches if provided
    progress = _pipeline_progress.get(company_code, {})
    if progress and connection_id is not None and progress.get("connection_id") != connection_id:
        progress = {}
    if progress:
        mem_conn_id = progress.get("connection_id")
        if mem_conn_id and mem_conn_id > 0:
            if not await _user_can_access_connection(
                db,
                connection_id=int(mem_conn_id),
                current_user=current_user,
            ):
                progress = {}

    total_records = 0
    is_ready = False
    status = progress.get("status", "idle")
    percent = progress.get("percent", 0)
    completed_at = progress.get("completed_at") or progress.get("updated_at")
    artifact = None

    try:
        query = sa_select(KBPipelineArtifact).where(
            KBPipelineArtifact.company_code == company_code
        )
        if connection_id is not None:
            query = query.where(KBPipelineArtifact.connection_id == connection_id)
        else:
            query = query.order_by(KBPipelineArtifact.updated_at.desc())
        result = await db.execute(query.limit(1))
        artifact = result.scalar_one_or_none()
        if artifact and artifact.connection_id and artifact.connection_id > 0:
            if not await _user_can_access_connection(
                db,
                connection_id=int(artifact.connection_id),
                current_user=current_user,
            ):
                artifact = None
        if artifact:
            is_ready = artifact.pipeline_status in ("success", "cancelled")

            # Fill status/percent from DB if in-memory is empty (post-restart)
            if not progress:
                _STATUS_REMAP = {"success": "complete"}
                status = _STATUS_REMAP.get(artifact.pipeline_status, artifact.pipeline_status)
                percent = artifact.pipeline_percent or 0

            # completed_at: prefer in-memory, fall back to DB
            if not completed_at:
                completed_at = (
                    artifact.completed_at.isoformat() + "Z" if artifact.completed_at
                    else artifact.updated_at.isoformat() + "Z" if artifact.updated_at
                    else None
                )
    except Exception as e:
        logger.warning("[KB] completion-status DB check failed: %s", e)

    # Always fetch live record count from Qdrant — reflects current state after
    # incremental updates which don't update artifact.record_count accurately.
    stats_connection_id = connection_id
    if stats_connection_id is None and artifact and artifact.connection_id:
        stats_connection_id = int(artifact.connection_id)
    try:
        from knowledge_base.storage.qdrant_kb_store import get_kb_collection_stats
        if stats_connection_id:
            qdrant_stats = await get_kb_collection_stats(company_code, stats_connection_id)
            total_records = qdrant_stats.get("points_count") or 0
        else:
            total_records = progress.get("total_records", 0)
    except Exception as e:
        logger.warning("[KB] completion-status Qdrant count failed: %s", e)
        total_records = progress.get("total_records", 0)

    if is_ready and total_records == 0:
        is_ready = False

    if status == "running":
        message = f"Knowledge base pipeline is running… ({percent}% complete)"
    elif status == "retrying":
        message = "Knowledge base pipeline is restarting…"
    elif status == "cancelled" and is_ready:
        message = "Last rebuild was cancelled — your previous knowledge base is still active."
    elif status == "cancelled":
        message = "Knowledge base pipeline was cancelled. Use POST /kb/pipeline-retry to build your knowledge base."
    elif status == "failed":
        message = "Knowledge base pipeline failed. Use POST /kb/pipeline-retry to try again."
    elif is_ready:
        message = "Your knowledge base is ready! You can now ask technical questions about your data."
    else:
        message = "Knowledge base has not been built yet. Run the pipeline to get started."

    if status in ("running", "retrying"):
        next_steps = []
    elif status == "failed":
        next_steps = ["Retry the pipeline using POST /kb/pipeline-retry"]
    elif status == "cancelled" and is_ready:
        next_steps = [
            "Your previous knowledge base is still active",
            "Rebuild using POST /kb/pipeline-retry",
        ]
    elif status == "cancelled":
        next_steps = ["Retry the pipeline using POST /kb/pipeline-retry"]
    elif is_ready:
        next_steps = [
            "Start asking questions in the chat",
            "Explore your schema",
            "View table recommendations",
        ]
    else:
        next_steps = []

    return KBCompletionStatus(
        is_ready=is_ready,
        status=status or "idle",
        percent=percent,
        completed_at=completed_at,
        total_records=total_records,
        message=message,
        next_steps=next_steps,
    )


# ---------------------------------------------------------------------------
# 14. HITL — pending questions for active gates
# ---------------------------------------------------------------------------
# Governed KB Pipeline Runs & HITL Endpoints
# ---------------------------------------------------------------------------


class CreateKBPipelineRunRequest(BaseModel):
    model_config = {"extra": "ignore"}

    connection_id: Optional[int] = None
    priority: Optional[int] = Field(
        default=5,
        ge=0,
        le=10,
        description="Celery queue priority (0-10). Higher runs before lower when queued.",
    )


@router.post("/connections/{connection_id}/preflight")
async def verify_kb_connection_preflight(
    connection_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Stage 0: verify and persist a bounded, read-only source capability profile."""
    from knowledge_base.governance.capability_service import (
        profile_response,
        run_connection_preflight,
    )

    company_code = str(current_user.company_id)
    logger.info(
        "KB_PREFLIGHT_API_REQUEST connection_id=%s",
        connection_id,
    )
    connection = await _require_connection_access(
        db,
        connection_id=connection_id,
        current_user=current_user,
        write=True,
    )
    if getattr(connection, "company_code", None) not in (None, "", company_code):
        raise HTTPException(status_code=404, detail="Connection not found or access denied")

    profile = await run_connection_preflight(
        db,
        connection=connection,
        current_user=current_user,
        company_code=company_code,
    )
    response = profile_response(profile)
    logger.info(
        "KB_PREFLIGHT_API_RESULT connection_id=%s ready=%s status=%s "
        "blocking_reason=%s read_only_verified=%s metadata_ready=%s",
        connection_id,
        response["ready"],
        response["status"],
        response.get("blocking_reason"),
        response["read_only_verified"],
        all(response["metadata_access"].get(key) for key in ("tables", "columns", "keys")),
    )
    return response


@router.get("/connections/{connection_id}/preflight")
async def get_kb_connection_preflight(
    connection_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return the latest tenant-scoped Stage 0 profile without probing the source."""
    from knowledge_base.governance.capability_service import (
        load_latest_profile,
        profile_response,
    )

    company_code = str(current_user.company_id)
    connection = await _require_connection_access(
        db,
        connection_id=connection_id,
        current_user=current_user,
    )
    if getattr(connection, "company_code", None) not in (None, "", company_code):
        raise HTTPException(status_code=404, detail="Connection not found or access denied")

    try:
        loaded = await load_latest_profile(
            db,
            company_code=company_code,
            connection_id=connection_id,
        )
    except Exception as exc:
        logger.warning(
            "KB_PREFLIGHT_GET_INVALID connection_id=%s error_class=%s",
            connection_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=409,
            detail={
                "code": "preflight_invalid",
                "message": "Stored preflight is invalid; verify again.",
                "connection_id": connection_id,
                "ready": False,
                "reason": "preflight_invalid",
                "blocking_reason": "preflight_invalid",
                "preflight_endpoint": f"/kb/connections/{connection_id}/preflight",
            },
        ) from exc
    if loaded is None:
        logger.info("KB_PREFLIGHT_GET_MISSING connection_id=%s", connection_id)
        raise HTTPException(
            status_code=404,
            detail={
                "code": "preflight_required",
                "message": "Connection preflight has not been run.",
                "connection_id": connection_id,
                "ready": False,
                "reason": "preflight_required",
                "blocking_reason": "preflight_required",
                "preflight_endpoint": f"/kb/connections/{connection_id}/preflight",
            },
        )
    _, profile = loaded
    return profile_response(profile)


@router.post("/runs", status_code=status.HTTP_202_ACCEPTED)
async def create_governed_kb_run(
    connection_id: Optional[int] = Query(None, description="Connection ID for the KB run"),
    payload: Optional[CreateKBPipelineRunRequest] = Body(None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Create one durable governed run and queue its persisted execution plan.
    """
    import hashlib
    import uuid
    import json
    from sqlalchemy import select as sa_select
    from knowledge_base.governance import run_service
    from models import TableInfo, CompanyConfigDocument

    target_conn_id = (payload.connection_id if payload and payload.connection_id else None) or connection_id
    if not target_conn_id:
        raise HTTPException(status_code=400, detail="connection_id is required as a query parameter or in the JSON payload")

    company_code = str(current_user.company_id)
    logger.info(
        "KB_RUN_CREATE_REQUEST connection_id=%s priority=%s",
        target_conn_id,
        getattr(payload, "priority", None) if payload else None,
    )
    connection = await _require_connection_access(
        db,
        connection_id=target_conn_id,
        current_user=current_user,
        write=True,
    )

    # Keep connection settings stable from Stage 0 validation through durable
    # run creation. Connection edits must wait for this transaction to finish.
    connection = (
        await db.execute(
            sa_select(Connection)
            .where(Connection.id == target_conn_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    if getattr(connection, "company_code", None) not in (None, "", company_code):
        raise HTTPException(status_code=404, detail="Connection not found or access denied")
    from knowledge_base.governance.capability_service import (
        CapabilityProfileRequiredError,
        require_fresh_ready_profile,
    )

    try:
        capability_profile = await require_fresh_ready_profile(
            db,
            company_code=company_code,
            connection=connection,
        )
    except CapabilityProfileRequiredError as exc:
        logger.warning(
            "KB_RUN_CREATE_BLOCKED connection_id=%s reason=%s stage=preflight",
            target_conn_id,
            exc.code,
        )
        raise HTTPException(
            status_code=409,
            detail={
                "code": exc.code,
                "message": "Run connection preflight before creating a knowledge-base run.",
                "connection_id": target_conn_id,
                "ready": False,
                "reason": exc.code,
                "blocking_reason": exc.code,
                "preflight_endpoint": f"/kb/connections/{target_conn_id}/preflight",
            },
        ) from exc

    # Stage 1 consumes stored Stage 0 metadata; it must not probe the source.
    t_stmt = sa_select(TableInfo).where(
        TableInfo.connection_id == target_conn_id
    )
    t_rows = (await db.execute(t_stmt)).scalars().all()

    tables_dict = {}
    foreign_keys = []
    dialect = str(getattr(capability_profile, "dialect", "") or "").lower()
    for trow in t_rows:
        try:
            s_info = json.loads(trow.schema_info or "{}")
        except Exception:
            s_info = {}
        if not isinstance(s_info, dict):
            s_info = {}
        # Mongo Stage 0 stores sampled leaf fields; Stage 1 / agents need columns.
        if dialect == "mongodb" or (
            not s_info.get("columns") and isinstance(s_info.get("fields"), list)
        ):
            from knowledge_base.governance.mongo_schema_bridge import (
                bridge_table_entry_for_snapshot,
            )

            entry = bridge_table_entry_for_snapshot(
                trow.table_name,
                s_info,
                description=str(trow.description or ""),
            )
            tables_dict[trow.table_name] = entry
            continue

        cols = s_info.get("columns", []) if isinstance(s_info, dict) else []
        source_comment = s_info.get("table_comment") if isinstance(s_info, dict) else None
        table_foreign_keys = (
            s_info.get("foreign_keys", [])
            if isinstance(s_info, dict)
            else []
        )
        primary_key = []
        if isinstance(s_info, dict):
            primary_key = list(s_info.get("primary_key") or [])
        if not primary_key and isinstance(cols, list):
            for col in cols:
                if not isinstance(col, dict):
                    continue
                if col.get("is_primary") or col.get("is_primary_key") or col.get("primary_key"):
                    name = col.get("name") or col.get("column_name")
                    if name and name not in primary_key:
                        primary_key.append(name)
        tables_dict[trow.table_name] = {
            "columns": cols,
            "comment": source_comment or trow.description or "",
            "primary_key": primary_key,
        }
        if isinstance(table_foreign_keys, list) and table_foreign_keys:
            tables_dict[trow.table_name]["foreign_keys"] = table_foreign_keys
        for fk in table_foreign_keys if isinstance(table_foreign_keys, list) else []:
            if not isinstance(fk, dict):
                continue
            foreign_keys.append({
                "constraint_name": fk.get("constraint_name"),
                "left_table": fk.get("left_table") or trow.table_name,
                "left_columns": fk.get("left_columns") or [fk.get("left_column") or fk.get("column")],
                "right_table": fk.get("right_table") or fk.get("ref_table"),
                "right_columns": fk.get("right_columns") or [fk.get("right_column") or fk.get("ref_column")],
            })

    snapshot = {
        "schema_snapshot_version": 2,
        "dialect": capability_profile.dialect,
        "tables": tables_dict,
        "foreign_keys": foreign_keys if dialect != "mongodb" else [],
    }

    if not snapshot.get("tables"):
        raise HTTPException(
            status_code=400,
            detail="Stage 0 metadata profile is missing or blocking; inspect connection tables first.",
        )

    # Auto-discover company documents
    doc_res = await db.execute(
        sa_select(CompanyConfigDocument).where(
            CompanyConfigDocument.company_code == company_code
        )
    )
    docs = doc_res.scalars().all()
    manifest = [
        {
            "id": d.id,
            "file_name": d.file_name or (d.file_url.split("/")[-1] if d.file_url else f"doc_{d.id}"),
            "file_url": d.file_url,
            "file_key": d.file_key,
            # file_key identifies the immutable uploaded object without making
            # Stage 1 download documents inline. The worker verifies this token
            # before bounded extraction and persists it after successful use.
            "content_hash": (
                hashlib.sha256(d.file_key.encode()).hexdigest()
                if d.file_key
                else None
            ),
            "context_status": d.context_status,
            "readable_summary": d.readable_summary,
            "updated_at": d.updated_at.isoformat() if d.updated_at else None,
        }
        for d in docs if d.file_url
    ]

    run_id = f"run_{uuid.uuid4().hex[:16]}"
    run_priority = (payload.priority if payload and payload.priority is not None else 5)

    active_run = (
        await db.execute(
            _active_kb_run_for_update_stmt(
                company_code=company_code,
                connection_id=target_conn_id,
            )
        )
    ).scalar_one_or_none()
    if active_run is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "A knowledge-base pipeline run is already active for this connection.",
                "run_id": active_run.run_id,
                "workflow_state": active_run.workflow_state,
                "status_endpoint": f"/kb/runs/{active_run.run_id}/status",
                "events_endpoint": f"/kb/runs/{active_run.run_id}/events",
            },
        )

    from config.settings import ENABLE_VALUE_GROUNDING
    from knowledge_base.governance.utils import canonical_json, utcnow
    from knowledge_base.hitl.schemas import (
        Stage1CapabilityProfile,
        Stage1Configuration,
        Stage1RunSnapshot,
    )
    from knowledge_base.orchestrator.incremental_pipeline import compute_run_plan

    configuration = Stage1Configuration(
        value_grounding_enabled=bool(ENABLE_VALUE_GROUNDING),
        profile_limits={
            "statement_timeout_ms": int(
                getattr(connection, "statement_timeout_ms", 30000) or 30000
            ),
        },
        timeout_strategy=capability_profile.timeout_strategy,
    )
    run_plan = await compute_run_plan(
        db,
        company_code,
        target_conn_id,
        schema_snapshot=snapshot,
        document_manifest=manifest,
        run_id=run_id,
        value_grounding_enabled=configuration.value_grounding_enabled,
    )
    plan_payload = run_plan.model_dump(mode="json")
    plan_json = canonical_json(plan_payload)

    import hashlib
    snapshot_created_at = utcnow()
    capability_snapshot = Stage1RunSnapshot(
        created_at=snapshot_created_at,
        company_code=company_code,
        connection_id=target_conn_id,
        created_by=current_user.id,
        capability_profile=Stage1CapabilityProfile(
            profile_id=capability_profile.profile_id,
            profile_version=capability_profile.profile_version,
            verified_at=capability_profile.verified_at,
            expires_at=capability_profile.expires_at,
            dialect=capability_profile.dialect,
            read_only_verified=capability_profile.read_only_verified,
            supports_source_comments=capability_profile.supports_source_comments,
            supports_statement_timeout=capability_profile.supports_statement_timeout,
            metadata_access=capability_profile.metadata_access.model_dump(),
            connection_health=capability_profile.connection_health,
        ),
        configuration=configuration,
        execution_plan=run_plan,
        execution_plan_checksum=hashlib.sha256(plan_json.encode("utf-8")).hexdigest(),
    )

    run = await run_service.create_run(
        db,
        run_id=run_id,
        company_code=company_code,
        connection_id=target_conn_id,
        created_by=current_user.id,
        schema_snapshot=snapshot,
        document_manifest=manifest,
        plan_json=plan_json,
        capability_config_snapshot=canonical_json(capability_snapshot.model_dump(mode="json")),
        input_snapshot_version=capability_snapshot.snapshot_version,
        dispatch_status="retry_pending",
        queued_at=snapshot_created_at,
        priority=run_priority,
    )
    await db.commit()
    logger.info(
        "KB_RUN_CREATE_COMMITTED run_id=%s connection_id=%s state=%s "
        "dispatch_status=%s mode=%s table_count=%s document_count=%s",
        run_id,
        target_conn_id,
        run.workflow_state,
        run.dispatch_status,
        run_plan.mode,
        len(tables_dict),
        len(manifest),
    )

    from knowledge_base.governance.status_service import build_run_status_payload
    from services.job_dispatcher import dispatch_kb_segment_a

    try:
        logger.info(
            "KB_RUN_DISPATCH_START run_id=%s connection_id=%s segment=segment_a",
            run_id,
            target_conn_id,
        )
        dispatch_result = await dispatch_kb_segment_a(run_id)
        run.dispatch_status = (
            "accepted" if dispatch_result.get("status") in {"enqueued", "spawned"}
            else "dispatch_failed"
        )
        run.blocking_reason = None if run.dispatch_status == "accepted" else "dispatch_failed"
        logger.info(
            "KB_RUN_DISPATCH_RESULT run_id=%s connection_id=%s segment=segment_a "
            "dispatcher_status=%s persisted_status=%s",
            run_id,
            target_conn_id,
            dispatch_result.get("status"),
            run.dispatch_status,
        )
    except Exception:
        logger.exception("Failed to dispatch durable KB run %s", run_id)
        run.dispatch_status = "dispatch_failed"
        run.blocking_reason = "dispatch_failed"
    await db.commit()

    return await build_run_status_payload(
        db,
        company_code=company_code,
        run_id=run_id,
        run=run,
    )


@router.patch("/runs/{run_id}")
async def update_governed_kb_run(
    run_id: str,
    priority: Optional[int] = Query(
        None,
        ge=0,
        le=10,
        description="Update queue priority while run is waiting (not executing)",
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Update mutable fields on a governed KB run.

    Priority changes apply to the next Celery dispatch; messages already in
    RabbitMQ are not reordered.
    """
    from knowledge_base.governance.run_service import RunNotFoundError
    from knowledge_base.governance.status_service import build_run_status_payload
    from services.priority_manager import PriorityManager

    if priority is None:
        raise HTTPException(status_code=400, detail="At least one field is required (priority).")

    company_code = str(current_user.company_id)
    try:
        run = await _load_accessible_run_or_404(
            db,
            company_code=company_code,
            run_id=run_id,
            current_user=current_user,
        )
    except RunNotFoundError as exc:
        raise HTTPException(status_code=404, detail="KB pipeline run not found") from exc

    _require_run_creator_or_admin(run, current_user)

    updated = await PriorityManager.set_priority(db, run_id, priority)
    if not updated:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot update priority for run in state '{run.workflow_state}'. "
                "Only waiting runs (created, queued, clarification, final review, failed) can be modified."
            ),
        )

    await db.commit()
    return await build_run_status_payload(
        db,
        company_code=company_code,
        run_id=run_id,
    )


@router.get("/runs/{run_id}/hitl/pending")
async def get_pending_hitl_questions(
    run_id: str,
    gate: Optional[str] = Query(None, description="Filter by gate: join_clarification | semantic_clarification"),
    refresh_display: bool = Query(
        False,
        description="Re-queue background business-language rewrite for pending questions (never runs LLM inline).",
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Return all pending (unanswered) HITL questions for a pipeline run.

    Results are ordered newest-first. Pass the optional ``?gate=`` parameter
    to scope results to a single gate (e.g., ``join_clarification`` or ``semantic_clarification``).
    """
    from knowledge_base.governance.constants import Gate as GateEnum, WorkflowState
    from knowledge_base.governance.utils import canonical_json, safe_json_loads

    company_code = str(current_user.company_id)
    run = await _load_accessible_run_or_404(
        db,
        company_code=company_code,
        run_id=run_id,
        current_user=current_user,
    )
    connection_id = run.connection_id

    from knowledge_base.governance.hitl_display_rewrite import (
        enqueue_hitl_display_rewrite,
        get_hitl_display_status_for_response,
    )

    if refresh_display and gate in (
        GateEnum.JOIN_CLARIFICATION.value,
        GateEnum.SEMANTIC_CLARIFICATION.value,
    ):
        await enqueue_hitl_display_rewrite(run_id, gate, force=True)

    valid_gates = {None, GateEnum.JOIN_CLARIFICATION.value, GateEnum.SEMANTIC_CLARIFICATION.value}
    if gate is not None and gate not in valid_gates:
        raise HTTPException(status_code=422, detail=f"Invalid gate '{gate}'. Valid: {[g for g in valid_gates if g]}")

    # For semantic_clarification, validate run state
    if gate == GateEnum.SEMANTIC_CLARIFICATION.value:
        if run.workflow_state != WorkflowState.SEMANTIC_CLARIFICATION.value:
            raise HTTPException(
                status_code=409,
                detail=f"Run '{run_id}' is in state '{run.workflow_state}', expected '{WorkflowState.SEMANTIC_CLARIFICATION.value}'",
            )

    rows = await get_pending_questions(
        db,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        gate=gate,
    )

    parsed_by_row_id = {}
    linked_relationships = {}
    if gate in (None, GateEnum.JOIN_CLARIFICATION.value):
        from sqlalchemy import select

        from knowledge_base.governance.question_service import sanitize_gate1_question
        from knowledge_base.governance.schema_catalog import SchemaCatalog
        from models import KBKnowledgeRelationship

        relationship_ids = set()
        for row in rows:
            if row.gate != GateEnum.JOIN_CLARIFICATION.value or not row.payload_json:
                continue
            try:
                from knowledge_base.hitl.schemas import ClarificationQuestion as CQ
                question = CQ.model_validate_json(row.payload_json)
                parsed_by_row_id[row.id] = question
                relationship_ids.update(question.linked_ids or ([question.linked_id] if question.linked_id else []))
            except Exception:
                continue

        if relationship_ids:
            result = await db.execute(
                select(KBKnowledgeRelationship).where(
                    KBKnowledgeRelationship.id.in_(relationship_ids),
                    KBKnowledgeRelationship.company_code == company_code,
                    KBKnowledgeRelationship.connection_id == connection_id,
                    KBKnowledgeRelationship.run_id == run_id,
                )
            )
            linked_relationships = {relationship.id: relationship for relationship in result.scalars().all()}

        catalog = SchemaCatalog.from_snapshot(safe_json_loads(run.schema_snapshot_json, default={}) or {})
        parsed_by_row_id = {
            row_id: sanitize_gate1_question(
                question,
                catalog=catalog,
                relationships=linked_relationships,
            )
            for row_id, question in parsed_by_row_id.items()
        }

    questions = []
    for r in rows:
        parsed = {}
        parsed_model = parsed_by_row_id.get(r.id)
        if parsed_model is not None:
            parsed = parsed_model.model_dump()
        elif r.payload_json:
            try:
                from knowledge_base.hitl.schemas import ClarificationQuestion as CQ
                parsed = CQ.model_validate_json(r.payload_json).model_dump()
            except Exception:
                parsed = {}

        question_entry = {
            "id":            r.id,
            "company_code":  r.company_code,
            "connection_id": r.connection_id,
            "run_id":        r.run_id,
            "gate":          r.gate,
            "question_id":   r.question_id,
            "payload_json":  parsed_model.model_dump_json() if parsed_model is not None else r.payload_json,
            "status":        r.status,
            "created_at":    r.created_at.isoformat() if r.created_at else None,
        }

        if parsed:
            from knowledge_base.governance.question_service import business_safe_question_payload
            from knowledge_base.hitl.schemas import ClarificationQuestion as CQ

            safe_parsed = business_safe_question_payload(CQ.model_validate(parsed))
            ic = parsed.get("input_contract") or {}
            question_entry["parsed_question"] = {
                **safe_parsed,
                "other": {
                    "enabled": ic.get("allow_other", True),
                    "label": "Other",
                    "input_type": ic.get("other_input_type", "text"),
                    "max_length": ic.get("other_max_length", 1000),
                },
            }
            question_entry["payload_json"] = canonical_json(safe_parsed)

        questions.append(question_entry)

    return {
        "run_id":       run_id,
        "company_code": company_code,
        "connection_id": connection_id,
        "gate":         gate,
        "questions":    questions,
        "count":        len(questions),
        "display_rewrite": get_hitl_display_status_for_response(run, gate),
    }


class HITLAnswerRequest(BaseModel):
    answers: List[Dict[str, Any]]


def _normalize_hitl_answers(raw_answers: List[Dict[str, Any]]):
    from pydantic import ValidationError

    from knowledge_base.hitl.schemas import (
        AnswerAction,
        ClarificationAnswer,
    )

    valid_actions = set(get_args(AnswerAction))
    legacy_action_map = {
        "confirm": "select",
        "override": "select",
        "not_a_join": "reject",
        "submit": "provide",
    }
    normalized_answers = []

    for raw in raw_answers:
        raw_action = str(raw.get("action") or "").strip()
        try:
            if raw_action in valid_actions:
                normalized_answers.append(ClarificationAnswer.model_validate(raw))
                continue

            mapped_action = legacy_action_map.get(raw_action)
            if not mapped_action:
                raise ValueError(f"Unsupported HITL action '{raw_action}'")

            chosen = raw.get("chosen") or {}
            normalized_answers.append(
                ClarificationAnswer(
                    question_id=str(raw.get("question_id", "")),
                    action=mapped_action,
                    chosen_option_id=(
                        chosen.get("option_id")
                        or chosen.get("right_table")
                        if mapped_action == "select"
                        else None
                    ),
                    structured_value=(
                        raw.get("structured_value")
                        if mapped_action == "provide"
                        else None
                    ),
                )
            )
        except (ValidationError, ValueError) as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid answer for question '{raw.get('question_id', '')}': {exc}",
            ) from exc

    return normalized_answers


class PublishKBRunRequest(BaseModel):
    approve_all: bool = False
    approved_record_keys: List[str] = Field(default_factory=list)
    rejected_record_keys: List[str] = Field(default_factory=list)
    finalize_unselected_as_rejected: bool = False


@router.post("/runs/{run_id}/hitl/{gate}/answers")
async def submit_hitl_gate_answers(
    run_id: str,
    gate: str,
    submission: ClarificationAnswerBatch,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Canonical endpoint to submit clarification answers for a specific HITL gate.

    Accepts ClarificationAnswerBatch.
    Supported gates: 'semantic_clarification' (Gate 2) and 'join_clarification' (Gate 1).
    """
    from knowledge_base.governance.answer_service import BatchValidationError, submit_gate1_answers, submit_gate2_answers
    from knowledge_base.governance.constants import Gate as GateEnum, WorkflowState

    company_code = str(current_user.company_id)

    valid_gates = {GateEnum.SEMANTIC_CLARIFICATION.value, GateEnum.JOIN_CLARIFICATION.value}
    if gate not in valid_gates:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid gate '{gate}'. Supported: {sorted(list(valid_gates))}",
        )

    run = await _load_accessible_run_or_404(
        db,
        company_code=company_code,
        run_id=run_id,
        current_user=current_user,
        write=True,
    )
    _require_run_creator(run, current_user)
    _reject_if_run_cancelled(run, action="submit HITL answers for")
    connection_id = run.connection_id

    from config import settings
    from fastapi.responses import JSONResponse

    from knowledge_base.governance.async_submit_jobs import (
        JOB_STATUS_PENDING,
        count_pending_hitl_questions,
        enqueue_hitl_answer_batch,
        get_async_submit_job,
        job_is_in_flight,
        persist_hitl_answer_submission,
    )

    if settings.KB_HITL_ANSWER_ASYNC_ENABLED:
        expected_state = (
            WorkflowState.SEMANTIC_CLARIFICATION.value
            if gate == GateEnum.SEMANTIC_CLARIFICATION.value
            else WorkflowState.JOIN_CLARIFICATION.value
        )
        if run.workflow_state != expected_state:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Run '{run_id}' is in state '{run.workflow_state}', expected '{expected_state}'",
            )
        if job_is_in_flight(get_async_submit_job(run, gate)):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Answer batch for gate '{gate}' is already processing.",
            )
        pending_count = await count_pending_hitl_questions(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            gate=gate,
            round_num=run.current_round or 1,
        )
        if len(submission.answers) != pending_count:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    f"Answer batch size {len(submission.answers)} does not match "
                    f"{pending_count} pending blocking questions for gate '{gate}'."
                ),
            )
        submission_id = persist_hitl_answer_submission(
            run,
            gate=gate,
            submission_json=submission.model_dump_json(),
            answered_by=current_user.id,
            total=pending_count,
        )
        await db.commit()
        dispatch_result = await enqueue_hitl_answer_batch(run_id, gate)
        job_meta = get_async_submit_job(run, gate)
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={
                "run_id": run_id,
                "gate": gate,
                "state": "hitl_answers_processing",
                "submission_id": submission_id,
                "answered_count": 0,
                "total": pending_count,
                "dispatch_status": (dispatch_result or {}).get("status"),
                "async_submit": {
                    "status": job_meta.get("status") or JOB_STATUS_PENDING,
                    "submission_id": submission_id,
                },
            },
        )

    if gate == GateEnum.SEMANTIC_CLARIFICATION.value:
        if run.workflow_state != WorkflowState.SEMANTIC_CLARIFICATION.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Run '{run_id}' is in state '{run.workflow_state}', expected '{WorkflowState.SEMANTIC_CLARIFICATION.value}'",
            )

        try:
            result = await submit_gate2_answers(
                db,
                company_code=company_code,
                connection_id=connection_id,
                run_id=run_id,
                submission=submission,
                answered_by=current_user.id,
            )
        except BatchValidationError as exc:
            await db.rollback()
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.as_detail())

        await db.commit()

        changed_keys = getattr(result, "changed_record_keys", [])
        dispatch_status = "failed"
        try:
            from services.job_dispatcher import dispatch_kb_segment_b2
            dispatch_result = await dispatch_kb_segment_b2(
                run_id=run_id,
                changed_record_keys=changed_keys,
            )
            dispatch_status = dispatch_result["status"]
        except Exception:
            logger.warning("[HITL] Failed to dispatch B2 job for run '%s'", run_id, exc_info=True)

        return {
            "run_id": run_id,
            "state": getattr(result, "workflow_state", WorkflowState.SEGMENT_B2_QUEUED.value),
            "answered_count": result.answered_count,
            "changed_record_keys": changed_keys,
            "dispatch_status": dispatch_status,
        }

    else:
        # Gate 1 answer path (join_clarification)
        if run.workflow_state != WorkflowState.JOIN_CLARIFICATION.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Run '{run_id}' is in state '{run.workflow_state}', expected '{WorkflowState.JOIN_CLARIFICATION.value}'",
            )

        try:
            result = await submit_gate1_answers(
                db,
                company_code=company_code,
                connection_id=connection_id,
                run_id=run_id,
                submission=submission,
                answered_by=current_user.id,
            )
        except BatchValidationError as exc:
            await db.rollback()
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.as_detail())

        await db.commit()

        dispatch_status = "failed"
        try:
            from services.job_dispatcher import dispatch_kb_segment_b1

            dispatch_result = await dispatch_kb_segment_b1(run_id)
            dispatch_status = dispatch_result["status"]
        except Exception:
            logger.warning("[HITL] Failed to dispatch B1 job for run '%s'", run_id, exc_info=True)

        return {
            "run_id": run_id,
            "state": result.next_state,
            "answered_count": result.answered_count,
            "changed_record_keys": [],
            "dispatch_status": dispatch_status,
        }


@router.post("/runs/{run_id}/hitl/answer")
async def submit_hitl_answers(
    run_id: str,
    payload: HITLAnswerRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Legacy compatibility adapter for Gate 1 and Gate 2 answers.
    Record user answers for Gate 1 (join_clarification) or Gate 2
    (semantic_clarification) questions and update matching proposals
    atomically via answer_service. After Gate 2 answers commit,
    dispatches run_segment_b2_job for recompute.
    """
    from knowledge_base.governance.answer_service import BatchValidationError, submit_gate1_answers, submit_gate2_answers
    from knowledge_base.governance.constants import Gate as GateEnum, WorkflowState
    from knowledge_base.governance.utils import canonical_json, safe_json_loads
    from knowledge_base.hitl.schemas import ClarificationAnswerBatch

    company_code = str(current_user.company_id)

    # Determine gate from run state
    run = await _load_accessible_run_or_404(
        db,
        company_code=company_code,
        run_id=run_id,
        current_user=current_user,
        write=True,
    )
    _require_run_creator(run, current_user)
    _reject_if_run_cancelled(run, action="submit HITL answers for")
    connection_id = run.connection_id

    batch = ClarificationAnswerBatch(
        answers=_normalize_hitl_answers(payload.answers)
    )

    if run.workflow_state == WorkflowState.SEMANTIC_CLARIFICATION.value:
        # Gate 2 answer path
        try:
            result = await submit_gate2_answers(
                db,
                company_code=company_code,
                connection_id=connection_id,
                run_id=run_id,
                submission=batch,
                answered_by=current_user.id,
            )
        except BatchValidationError as exc:
            await db.rollback()
            raise HTTPException(status_code=422, detail=exc.as_detail())
        plan_payload = safe_json_loads(run.plan_json, default={}) or {}
        plan_payload["pending_b2_changed_record_keys"] = list(
            getattr(result, "changed_record_keys", []) or []
        )
        run.plan_json = canonical_json(plan_payload)
        await db.commit()

        # Dispatch B2 recompute after successful commit
        changed_keys = getattr(result, 'changed_record_keys', [])
        dispatch_status = "failed"
        try:
            from services.job_dispatcher import dispatch_kb_segment_b2
            dispatch_result = await dispatch_kb_segment_b2(
                run_id=run_id,
                changed_record_keys=changed_keys,
            )
            dispatch_status = dispatch_result["status"]
        except Exception:
            logger.warning("[HITL] Failed to dispatch B2 job for run '%s'", run_id, exc_info=True)

        return {
            "run_id": run_id,
            "status": result.status,
            "answered_count": result.answered_count,
            "next_state": getattr(result, 'workflow_state', 'segment_b2_queued'),
            "dispatch_status": dispatch_status,
        }
    elif run.workflow_state == WorkflowState.JOIN_CLARIFICATION.value:
        # Gate 1 answer path (join_clarification)
        try:
            result = await submit_gate1_answers(
                db,
                company_code=company_code,
                connection_id=connection_id,
                run_id=run_id,
                submission=batch,
                answered_by=current_user.id,
            )
        except BatchValidationError as exc:
            await db.rollback()
            raise HTTPException(status_code=422, detail=exc.as_detail())
        await db.commit()

        dispatch_status = "failed"
        try:
            from services.job_dispatcher import dispatch_kb_segment_b1
            dispatch_result = await dispatch_kb_segment_b1(run_id)
            dispatch_status = dispatch_result["status"]
        except Exception:
            logger.exception("[HITL] Failed to dispatch B1 job for run '%s'", run_id)

        return {
            "run_id": run_id,
            "status": result.status,
            "answered_count": result.answered_count,
            "next_state": result.next_state,
            "dispatch_status": dispatch_status,
        }
    else:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Run '{run_id}' is in state '{run.workflow_state}', expected "
                f"'{WorkflowState.JOIN_CLARIFICATION.value}' or "
                f"'{WorkflowState.SEMANTIC_CLARIFICATION.value}'"
            ),
        )


@router.get("/runs/{run_id}")
async def get_governed_kb_run(
    run_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from knowledge_base.governance.run_service import RunNotFoundError
    from knowledge_base.governance.status_service import build_run_status_payload

    try:
        run = await _load_accessible_run_or_404(
            db,
            company_code=str(current_user.company_id),
            run_id=run_id,
            current_user=current_user,
        )
        return await build_run_status_payload(
            db,
            company_code=str(current_user.company_id),
            run_id=run_id,
            run=run,
        )
    except RunNotFoundError as exc:
        raise HTTPException(status_code=404, detail="KB pipeline run not found") from exc


def _final_review_payload(
    *,
    run_id: str,
    run: Any,
    items: List[Dict[str, Any]],
    summary: Optional[Dict[str, Any]],
    snapshot_meta: Dict[str, Any],
    batch_meta: Optional[Dict[str, Any]] = None,
    all_items_count: Optional[int] = None,
) -> Dict[str, Any]:
    full_count = all_items_count if all_items_count is not None else len(items)
    if summary is None and items:
        reason_counts: Dict[str, int] = {}
        for item in items:
            for reason in item.get("review_reasons", []):
                reason_counts[reason] = reason_counts.get(reason, 0) + 1
        summary = {
            "total": full_count,
            "actionable": sum(bool(item.get("allowed_actions")) for item in items),
            "read_only": sum(not item.get("allowed_actions") for item in items),
            "by_reason": reason_counts,
        }
    summary_out = summary or {
        "total": 0,
        "actionable": 0,
        "read_only": 0,
        "by_reason": {},
    }
    if full_count != len(items):
        summary_out = dict(summary_out)
        summary_out["total"] = full_count
        summary_out["returned"] = len(items)
    payload = {
        "run_id": run_id,
        "workflow_state": run.workflow_state,
        "reviewer": {
            "required_user_id": run.created_by,
            "creator_only": True,
        },
        "summary": summary_out or {
            "total": 0,
            "actionable": 0,
            "read_only": 0,
            "by_reason": {},
        },
        "items": items,
        "count": len(items),
        "snapshot": snapshot_meta,
    }
    if batch_meta:
        payload["batch"] = batch_meta
    return payload


async def _load_final_review_run_for_get(
    db: AsyncSession,
    *,
    company_code: str,
    run_id: str,
    current_user: User,
) -> Any:
    from knowledge_base.governance.constants import WorkflowState
    from knowledge_base.governance.review_service import has_unresolved_blockers

    run = await _load_accessible_run_or_404(
        db,
        company_code=company_code,
        run_id=run_id,
        current_user=current_user,
    )
    _require_run_creator(run, current_user)

    if run.workflow_state != WorkflowState.FINAL_REVIEW.value:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Run '{run_id}' is in state '{run.workflow_state}', expected '{WorkflowState.FINAL_REVIEW.value}'",
        )

    if await has_unresolved_blockers(
        db,
        company_code=company_code,
        connection_id=run.connection_id,
        run_id=run_id,
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Run '{run_id}' has pending clarification questions or unresolved items blocking final review.",
        )
    return run


@router.get("/runs/{run_id}/review/meta")
async def get_final_review_meta(
    run_id: str,
    batch_size: Optional[int] = Query(
        None,
        ge=0,
        description="Optional batch size hint for projected pagination metadata.",
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Lightweight final-review snapshot status (no review items).
    Returns HTTP 202 while the snapshot is building.
    """
    from fastapi.responses import JSONResponse

    from knowledge_base.governance.final_review_snapshot_job import (
        SNAPSHOT_STATUS_BUILDING,
        SNAPSHOT_STATUS_FAILED,
        SNAPSHOT_STATUS_PENDING,
        SNAPSHOT_STATUS_READY,
        ensure_final_review_snapshot_queued,
        get_final_review_snapshot_status,
    )
    from knowledge_base.governance.final_review_surface import projected_batch_meta
    from knowledge_base.governance.review_service import load_final_review_snapshot

    company_code = str(current_user.company_id)
    run = await _load_final_review_run_for_get(
        db,
        company_code=company_code,
        run_id=run_id,
        current_user=current_user,
    )

    cached = load_final_review_snapshot(run)
    meta = get_final_review_snapshot_status(run)
    status_value = str(meta.get("status") or (cached or {}).get("status") or "").strip()
    if not status_value and cached and cached.get("items"):
        status_value = SNAPSHOT_STATUS_READY

    summary = (cached or {}).get("summary") if isinstance((cached or {}).get("summary"), dict) else None
    total_items = int((summary or {}).get("total") or meta.get("count") or len((cached or {}).get("items") or []))
    batch_meta = projected_batch_meta(total_items, batch_size=batch_size)

    snapshot_meta = {
        "cached": status_value == SNAPSHOT_STATUS_READY and bool(cached),
        "status": status_value or SNAPSHOT_STATUS_PENDING,
        "built_at": meta.get("built_at"),
        "fingerprint": meta.get("fingerprint"),
        "rebuilding": status_value == SNAPSHOT_STATUS_BUILDING,
        "error": meta.get("error") if status_value == SNAPSHOT_STATUS_FAILED else None,
    }
    if meta.get("display_rewrite"):
        snapshot_meta["display_rewrite"] = meta.get("display_rewrite")

    body = {
        "run_id": run_id,
        "workflow_state": run.workflow_state,
        "summary": summary or {
            "total": total_items,
            "actionable": 0,
            "read_only": 0,
            "by_reason": {},
        },
        "snapshot": snapshot_meta,
        "batch": batch_meta,
        "review_endpoint": f"/kb/runs/{run_id}/review",
    }

    from knowledge_base.governance.final_review_snapshot_job import snapshot_is_servable

    if snapshot_is_servable(cached):
        return body

    await ensure_final_review_snapshot_queued(run_id, cached)
    return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content=body)


@router.get("/runs/{run_id}/review")
async def get_final_review_items(
    run_id: str,
    refresh: bool = Query(
        False,
        description="When true, discard the persisted review snapshot and enqueue a background rebuild.",
    ),
    batch_index: int = Query(
        0,
        ge=0,
        description="Review batch index (used when batching or auto-batch is enabled).",
    ),
    batch_size: Optional[int] = Query(
        None,
        ge=0,
        description="Override batch size for this request (0 = full list).",
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Get items available for final human review.
    Requires run to be in 'final_review' state.
    Returns HTTP 409 Conflict if run is not in 'final_review' or has pending clarification items.
    Returns HTTP 202 while the review snapshot is building in a background worker.
    """
    from fastapi.responses import JSONResponse

    from knowledge_base.governance.final_review_snapshot_job import (
        SNAPSHOT_STATUS_BUILDING,
        SNAPSHOT_STATUS_FAILED,
        SNAPSHOT_STATUS_PENDING,
        SNAPSHOT_STATUS_READY,
        get_final_review_snapshot_status,
    )
    from knowledge_base.governance.review_service import load_final_review_snapshot

    # Direct unit tests call this handler without FastAPI coercion.
    if not isinstance(batch_index, int):
        batch_index = 0
    if batch_size is not None and not isinstance(batch_size, int):
        batch_size = None

    company_code = str(current_user.company_id)
    run = await _load_final_review_run_for_get(
        db,
        company_code=company_code,
        run_id=run_id,
        current_user=current_user,
    )

    from config import settings
    from knowledge_base.governance.final_review_snapshot_job import (
        ensure_final_review_snapshot_queued,
        request_final_review_snapshot_refresh,
        snapshot_is_servable,
        wait_for_final_review_snapshot_ready,
    )
    from knowledge_base.governance.review_service import final_review_snapshot_is_stale

    snapshot_rebuilding = False
    if refresh:
        # Stale-while-revalidate: never wipe the list on refresh (FE often sends refresh=1 on load).
        await request_final_review_snapshot_refresh(run_id)
        snapshot_rebuilding = True

    def _ready_response(cached_snap: dict, *, rebuilding: bool = False):
        from knowledge_base.governance.final_review_surface import paginate_review_items

        all_items = cached_snap.get("items") or []
        summary = cached_snap.get("summary") if isinstance(cached_snap.get("summary"), dict) else None
        items, batch_meta = paginate_review_items(
            all_items,
            batch_index=batch_index,
            batch_size=batch_size,
        )
        from knowledge_base.governance.final_review_surface import enrich_review_summary

        summary = enrich_review_summary(all_items, summary)
        meta = {
            "cached": True,
            "status": SNAPSHOT_STATUS_READY,
            "built_at": cached_snap.get("built_at"),
            "fingerprint": cached_snap.get("fingerprint"),
        }
        dr = cached_snap.get("display_rewrite")
        if isinstance(dr, dict):
            meta["display_rewrite"] = dr
        if rebuilding:
            meta["rebuilding"] = True
        if cached_snap.get("stale"):
            meta["stale"] = True
        return _final_review_payload(
            run_id=run_id,
            run=run,
            items=items,
            summary=summary,
            snapshot_meta=meta,
            batch_meta=batch_meta if batch_meta.get("batch_size") else None,
            all_items_count=len(all_items),
        )

    cached = load_final_review_snapshot(run)
    if snapshot_is_servable(cached):
        list_stale = False
        if getattr(settings, "KB_FINAL_REVIEW_GET_LIVE_STALE_CHECK", True):
            list_stale = await final_review_snapshot_is_stale(
                db,
                company_code=company_code,
                connection_id=run.connection_id,
                run_id=run_id,
                cached_items=list(cached.get("items") or []),
                cached_record_keys=cached.get("record_keys")
                if isinstance(cached.get("record_keys"), list)
                else None,
            )
        if list_stale:
            await request_final_review_snapshot_refresh(run_id)
            snapshot_rebuilding = True
            cached = dict(cached)
            cached["stale"] = True
        return _ready_response(cached, rebuilding=snapshot_rebuilding)

    await ensure_final_review_snapshot_queued(run_id, cached)

    wait_seconds = float(getattr(settings, "KB_FINAL_REVIEW_GET_WAIT_SECONDS", 0) or 0)
    poll_interval = float(getattr(settings, "KB_FINAL_REVIEW_GET_POLL_INTERVAL_SECONDS", 0.75) or 0.75)
    if wait_seconds > 0:
        awaited = await wait_for_final_review_snapshot_ready(
            run_id,
            timeout_seconds=wait_seconds,
            poll_interval=poll_interval,
        )
        if snapshot_is_servable(awaited):
            run = await _load_accessible_run_or_404(
                db,
                company_code=company_code,
                run_id=run_id,
                current_user=current_user,
            )
            cached = load_final_review_snapshot(run)
            if snapshot_is_servable(cached):
                return _ready_response(cached, rebuilding=snapshot_rebuilding)

    cached = load_final_review_snapshot(run)
    snap_status = str((cached or {}).get("status") or "").strip()
    if not snap_status and cached and cached.get("items"):
        snap_status = SNAPSHOT_STATUS_READY

    meta = get_final_review_snapshot_status(run)
    status_value = meta.get("status") or snap_status or SNAPSHOT_STATUS_PENDING
    pending_summary = (cached or {}).get("summary") if isinstance((cached or {}).get("summary"), dict) else None
    pending_total = int((pending_summary or {}).get("total") or meta.get("count") or 0)
    body = _final_review_payload(
        run_id=run_id,
        run=run,
        items=[],
        summary=pending_summary or {
            "total": pending_total,
            "actionable": 0,
            "read_only": 0,
            "by_reason": {},
        },
        snapshot_meta={
            "cached": False,
            "status": status_value,
            "built_at": meta.get("built_at"),
            "fingerprint": meta.get("fingerprint"),
            "rebuilding": snapshot_rebuilding or status_value == SNAPSHOT_STATUS_BUILDING,
            "error": meta.get("error") if status_value == SNAPSHOT_STATUS_FAILED else None,
        },
        all_items_count=pending_total,
    )
    return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content=body)


@router.post("/runs/{run_id}/review/submit")
async def submit_final_review_decisions(
    run_id: str,
    submission: FinalReviewSubmission,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Submit human approval/edit/reject decisions for all items in final review.
    Validates the complete decision set and transitions the run to 'publish_queued'.
    Dispatches Segment C publication upon successful commit.
    """
    from knowledge_base.governance.constants import WorkflowState
    from knowledge_base.governance.review_service import (
        ReviewConflictError,
        ReviewValidationError,
        submit_final_review,
    )
    from knowledge_base.hitl.schemas import FinalReviewSubmission
    from services.job_dispatcher import dispatch_kb_segment_c

    company_code = str(current_user.company_id)
    run = await _load_accessible_run_or_404(
        db,
        company_code=company_code,
        run_id=run_id,
        current_user=current_user,
        write=True,
    )
    _require_run_creator(run, current_user)
    _reject_if_run_cancelled(run, action="submit review decisions for")
    connection_id = run.connection_id

    from config import settings
    from fastapi.responses import JSONResponse

    from knowledge_base.governance.async_submit_jobs import (
        FINAL_REVIEW_JOB_KEY,
        JOB_STATUS_PENDING,
        enqueue_final_review_submit,
        get_async_submit_job,
        job_is_in_flight,
        maybe_offload_final_review_submission_json,
        persist_final_review_submission,
    )

    if settings.KB_FINAL_REVIEW_SUBMIT_ASYNC_ENABLED:
        if run.workflow_state != WorkflowState.FINAL_REVIEW.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Run '{run_id}' is in state '{run.workflow_state}', expected '{WorkflowState.FINAL_REVIEW.value}'",
            )
        fr_job = get_async_submit_job(run, FINAL_REVIEW_JOB_KEY)
        if job_is_in_flight(fr_job):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "final_review_submit_in_flight",
                    "message": (
                        "Final review submission is already processing. "
                        f"Poll GET /kb/runs/{run_id}/status instead of submitting again."
                    ),
                    "async_submit": {
                        "status": fr_job.get("status"),
                        "submission_id": fr_job.get("submission_id"),
                        "total": fr_job.get("total"),
                        "submitted_at": fr_job.get("submitted_at"),
                    },
                },
            )
        import uuid as _uuid

        decision_count = len(submission.decisions or [])
        submission_json = submission.model_dump_json()
        submission_id = f"frsub_{_uuid.uuid4().hex[:16]}"
        redis_key = await maybe_offload_final_review_submission_json(
            submission_id,
            submission_json,
            decision_count,
        )
        persist_final_review_submission(
            run,
            submission_json=submission_json,
            answered_by=current_user.id,
            decision_count=decision_count,
            submission_redis_key=redis_key,
            submission_id=submission_id,
        )
        await db.commit()
        dispatch_result = await enqueue_final_review_submit(run_id)
        job_meta = get_async_submit_job(run, FINAL_REVIEW_JOB_KEY)
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={
                "run_id": run_id,
                "state": "final_review_submit_processing",
                "submission_id": submission_id,
                "message": "Review decisions accepted; processing in background.",
                "dispatch_status": (dispatch_result or {}).get("status"),
                "async_submit": {
                    "status": job_meta.get("status") or JOB_STATUS_PENDING,
                    "submission_id": submission_id,
                    "total": decision_count,
                },
            },
        )

    try:
        result = await submit_final_review(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            submission=submission,
            actor_id=current_user.id,
        )
    except ReviewValidationError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": getattr(exc, "code", "validation_error"),
                "message": getattr(exc, "message", str(exc)),
            },
        )
    except ReviewConflictError as exc:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except Exception:
        await db.rollback()
        raise

    await db.commit()

    next_state = result.get("state")
    if next_state == WorkflowState.PUBLISH_QUEUED.value:
        dispatch_status = "failed"
        try:
            dispatch_result = await dispatch_kb_segment_c(run_id=run_id)
            dispatch_status = dispatch_result["status"]
        except Exception:
            logger.warning("[FINAL REVIEW] Failed to dispatch Segment C job for run '%s'", run_id, exc_info=True)

        return {
            "run_id": run_id,
            "state": WorkflowState.PUBLISH_QUEUED.value,
            "dispatch_status": dispatch_status,
            "message": "Final review submitted successfully. Publication is queued.",
            "summary": {
                "approved_count": result.get("approved_count", 0),
                "rejected_count": result.get("rejected_count", 0),
                "edited_count": result.get("edited_count", 0),
            },
        }
    else:
        return {
            "run_id": run_id,
            "state": WorkflowState.SEMANTIC_CLARIFICATION.value,
            "message": "Edit introduced ambiguity. Gate 2 semantic clarification reopened.",
        }


@router.get("/runs/{run_id}/status")
async def get_governed_kb_run_status(
    run_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await get_governed_kb_run(
        run_id=run_id,
        current_user=current_user,
        db=db,
    )


@router.get("/runs/{run_id}/events")
@router.get("/runs/{run_id}/status/stream")
async def stream_governed_kb_run_status(
    run_id: str,
    request: Request,
    poll_interval: float = Query(
        default=2.0,
        ge=0.5,
        le=10.0,
        description="Polling interval in seconds",
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Stream tenant-scoped governed run state changes over SSE."""
    from knowledge_base.governance.run_service import RunNotFoundError
    from knowledge_base.governance.status_service import (
        build_run_status_payload,
        is_action_required_state,
    )

    company_code = str(current_user.company_id)
    try:
        accessible_run = await _load_accessible_run_or_404(
            db,
            company_code=company_code,
            run_id=run_id,
            current_user=current_user,
        )
    except RunNotFoundError as exc:
        raise HTTPException(status_code=404, detail="KB pipeline run not found") from exc

    initial_payload = await build_run_status_payload(
        db,
        company_code=company_code,
        run_id=run_id,
        run=accessible_run,
        include_pending_questions=False,
        include_vector_details=False,
    )

    def _status_marker(status_payload: dict) -> tuple:
        vector_indexing = status_payload.get("vector_indexing", {})
        progress_detail = status_payload.get("progress_detail") or {}
        return (
            status_payload.get("workflow_state"),
            status_payload.get("pending_questions_count"),
            status_payload.get("progress_percent"),
            progress_detail.get("current_node"),
            progress_detail.get("completed_nodes"),
            progress_detail.get("unit_completed"),
            progress_detail.get("unit_total"),
            str(vector_indexing.get("status") or ""),
            vector_indexing.get("phase"),
            vector_indexing.get("completed"),
            vector_indexing.get("failed"),
            vector_indexing.get("last_progress_at"),
            status_payload.get("updated_at"),
            status_payload.get("elapsed_seconds"),
        )

    async def event_generator():
        last_marker = _status_marker(initial_payload)
        heartbeat_count = 0
        consecutive_errors = 0
        yield "event: status\n" f"data: {json.dumps(initial_payload, default=str)}\n\n"
        while not await request.is_disconnected():
            try:
                async with db_manager.SessionLocal() as session:
                    status_payload = await build_run_status_payload(
                        session,
                        company_code=company_code,
                        run_id=run_id,
                    )

                consecutive_errors = 0
                marker = _status_marker(status_payload)
                state = str(status_payload.get("workflow_state") or "")
                periodic_status = (
                    heartbeat_count > 0 and heartbeat_count % 5 == 0
                )
                action_required = status_payload.get("action_required") is True
                terminal_status = (
                    status_payload.get("is_terminal") is True
                    or action_required
                )
                if marker != last_marker or periodic_status or terminal_status:
                    yield (
                        "event: status\n"
                        f"data: {json.dumps(status_payload, default=str)}\n\n"
                    )
                    last_marker = marker

                if action_required:
                    yield (
                        "event: action_required\n"
                        f"data: {json.dumps(status_payload, default=str)}\n\n"
                    )
                    break
                if status_payload.get("is_terminal") is True:
                    yield (
                        "event: complete\n"
                        f"data: {json.dumps(status_payload, default=str)}\n\n"
                    )
                    break

                if heartbeat_count % 5 == 0:
                    yield ": keep-alive\n\n"
                heartbeat_count += 1
                await asyncio.sleep(poll_interval)
            except asyncio.CancelledError:
                raise
            except Exception:
                consecutive_errors += 1
                logger.exception(
                    "Governed KB SSE poll failed for run '%s' (attempt %s)",
                    run_id,
                    consecutive_errors,
                )
                if consecutive_errors >= 5:
                    yield (
                        "event: error\n"
                        f"data: {json.dumps({'run_id': run_id, 'error': 'status_stream_failed'})}\n\n"
                    )
                    break
                await asyncio.sleep(min(poll_interval * consecutive_errors, 10.0))

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/runs/{run_id}/vector-index/retry")
async def retry_governed_kb_vector_indexing(
    run_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Creator/admin endpoint to retry failed vector outbox operations for a specific run.
    Resets failed outbox rows for this run, updates the run checkpoint, and dispatches the outbox worker.
    Does NOT re-run Segment C or duplicate relational publication.
    """
    from knowledge_base.governance.constants import WorkflowState
    from knowledge_base.governance.status_service import build_run_status_payload
    from knowledge_base.governance.vector_outbox_worker import (
        reset_retryable_outbox_rows,
        update_vector_index_run_checkpoint,
    )
    from services.job_dispatcher import dispatch_drain_vector_outbox

    run = await _load_accessible_run_or_404(
        db,
        company_code=str(current_user.company_id),
        run_id=run_id,
        current_user=current_user,
        write=True,
    )
    _require_run_creator(run, current_user)
    if run.workflow_state in (WorkflowState.CANCEL_REQUESTED.value, WorkflowState.CANCELLED.value):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot retry vector indexing for run in state '{run.workflow_state}'",
        )

    company_code = str(current_user.company_id)
    connection_id = run.connection_id
    logger.info(
        "KB_VECTOR_RETRY_REQUEST run_id=%s connection_id=%s workflow_state=%s",
        run_id,
        connection_id,
        run.workflow_state,
    )
    # 1. Reset in short ordered batches so the API does not deadlock with the
    # worker's SKIP LOCKED claim transaction.
    reset_count = await reset_retryable_outbox_rows(
        db,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
    )

    # 2. Update checkpoint
    await update_vector_index_run_checkpoint(
        db,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        phase="vector_queued" if reset_count > 0 else "vector_completed",
    )
    await db.commit()

    # 3. Dispatch outbox drain worker
    dispatch_res = await dispatch_drain_vector_outbox(batch_size=500)
    logger.info(
        "KB_VECTOR_RETRY_DISPATCHED run_id=%s connection_id=%s reset_count=%s dispatch_status=%s",
        run_id,
        connection_id,
        reset_count,
        dispatch_res.get("status") if isinstance(dispatch_res, dict) else type(dispatch_res).__name__,
    )

    # 4. Fetch updated run status
    updated_status = await build_run_status_payload(
        db,
        company_code=company_code,
        run_id=run_id,
    )

    return {
        "status": "success",
        "message": f"Reset {reset_count} failed vector index item(s) for retry.",
        "reset_count": reset_count,
        "dispatch_result": dispatch_res,
        "vector_indexing": updated_status.get("vector_indexing"),
    }



@router.post("/runs/{run_id}/resume")
async def resume_governed_kb_run(
    run_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Re-dispatch durable queued work or restore a cancelled run from its checkpoint."""
    from knowledge_base.governance.constants import WorkflowState
    from knowledge_base.governance import run_service
    from knowledge_base.governance.run_service import (
        ActiveRunConflictError,
        ResumeCancelledRunError,
    )
    from knowledge_base.governance.status_service import build_run_status_payload
    from knowledge_base.governance.utils import safe_json_loads
    from knowledge_base.governance.recovery_decision import checkpoint_for_state
    from services.job_dispatcher import (
        dispatch_kb_segment_a,
        dispatch_kb_segment_b1,
        dispatch_kb_segment_b2,
        dispatch_kb_segment_c,
    )

    company_code = str(current_user.company_id)
    run = await _load_accessible_run_or_404(
        db,
        company_code=company_code,
        run_id=run_id,
        current_user=current_user,
        write=True,
    )
    _require_run_creator(run, current_user)
    plan_payload = safe_json_loads(run.plan_json, default={}) or {}
    state = run.workflow_state
    logger.info(
        "KB_RUN_RESUME_REQUEST run_id=%s connection_id=%s state=%s",
        run_id,
        run.connection_id,
        state,
    )

    if state == WorkflowState.CANCEL_REQUESTED.value:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cancellation still in progress; wait until the run is cancelled before resuming",
        )

    if state == WorkflowState.CANCELLED.value:
        try:
            resume_result = await run_service.resume_cancelled_run(
                db,
                run_id=run_id,
                company_code=company_code,
                connection_id=int(run.connection_id),
            )
        except ActiveRunConflictError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot resume cancelled run while another active run exists: {exc.active_run_id}",
            ) from exc
        except ResumeCancelledRunError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc

        await db.commit()
        restored_state = resume_result["target_state"]
        resumed_from_state = resume_result["previous_state"]
        dispatch_status: str | None = None

        if run_service.is_dispatchable_resume_state(restored_state):
            if restored_state == WorkflowState.CREATED.value:
                dispatch = await dispatch_kb_segment_a(run_id)
            elif restored_state in (
                WorkflowState.SEGMENT_B1_QUEUED.value,
                WorkflowState.SEGMENT_B1_RUNNING.value,
            ):
                dispatch = await dispatch_kb_segment_b1(run_id)
            elif restored_state in (
                WorkflowState.SEGMENT_B2_QUEUED.value,
                WorkflowState.SEGMENT_B2_RUNNING.value,
            ):
                dispatch = await dispatch_kb_segment_b2(
                    run_id,
                    changed_record_keys=plan_payload.get("pending_b2_changed_record_keys") or [],
                )
            elif restored_state == WorkflowState.PUBLISH_QUEUED.value:
                dispatch = await dispatch_kb_segment_c(run_id)
            else:
                dispatch = {"status": "noop"}
            dispatch_status = dispatch["status"]
            logger.info(
                "KB_RUN_RESUME_DISPATCHED run_id=%s connection_id=%s previous_state=%s "
                "target_state=%s dispatch_status=%s",
                run_id,
                run.connection_id,
                resumed_from_state,
                restored_state,
                dispatch_status,
            )
            return {
                "status": "ok",
                "action": "resume",
                "run_id": run_id,
                "workflow_state": restored_state,
                "resumed_from_state": resumed_from_state,
                "resumed_from": checkpoint_for_state(restored_state),
                "last_safe_checkpoint": checkpoint_for_state(restored_state),
                "dispatch_status": dispatch_status,
                "message": "Run resumed from cancellation.",
            }

        status_payload = await build_run_status_payload(
            db,
            company_code=company_code,
            run_id=run_id,
        )
        logger.info(
            "KB_RUN_RESUME_WAITING run_id=%s connection_id=%s previous_state=%s "
            "target_state=%s next_action=%s",
            run_id,
            run.connection_id,
            resumed_from_state,
            restored_state,
            status_payload.get("next_action"),
        )
        return {
            "status": "ok",
            "action": "resume",
            "run_id": run_id,
            "workflow_state": restored_state,
            "resumed_from_state": resumed_from_state,
            "resumed_from": checkpoint_for_state(restored_state),
            "last_safe_checkpoint": checkpoint_for_state(restored_state),
            "dispatch_status": None,
            "next_action": status_payload.get("next_action"),
            "next_endpoint": status_payload.get("next_endpoint"),
            "message": "Run resumed from cancellation.",
        }

    if state == WorkflowState.CREATED.value:
        dispatch = await dispatch_kb_segment_a(run_id)
    elif state in (
        WorkflowState.SEGMENT_B1_QUEUED.value,
        WorkflowState.SEGMENT_B1_RUNNING.value,
    ):
        dispatch = await dispatch_kb_segment_b1(run_id)
    elif state in (
        WorkflowState.SEGMENT_B2_QUEUED.value,
        WorkflowState.SEGMENT_B2_RUNNING.value,
    ):
        dispatch = await dispatch_kb_segment_b2(
            run_id,
            changed_record_keys=plan_payload.get("pending_b2_changed_record_keys") or [],
        )
    elif state == WorkflowState.PUBLISH_QUEUED.value:
        dispatch = await dispatch_kb_segment_c(run_id)
    else:
        raise HTTPException(
            status_code=409,
            detail=f"Run in state '{state}' is not waiting for dispatch",
        )

    logger.info(
        "KB_RUN_REDISPATCH_RESULT run_id=%s connection_id=%s state=%s dispatch_status=%s",
        run_id,
        run.connection_id,
        state,
        dispatch.get("status"),
    )

    return {
        "status": "ok",
        "action": "resume",
        "run_id": run_id,
        "workflow_state": state,
        "resumed_from": checkpoint_for_state(state),
        "last_safe_checkpoint": checkpoint_for_state(state),
        "dispatch_status": dispatch["status"],
    }


@router.post("/runs/{run_id}/retry")
async def retry_failed_governed_kb_run(
    run_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Retry a failed governed run from its last safe segment checkpoint."""
    from knowledge_base.governance import run_service
    from knowledge_base.governance.constants import WorkflowState
    from knowledge_base.governance.run_service import (
        ActiveRunConflictError,
        RetryFailedRunError,
    )
    from knowledge_base.governance.utils import safe_json_loads
    from knowledge_base.governance.recovery_decision import checkpoint_for_state
    from services.job_dispatcher import (
        dispatch_kb_segment_a,
        dispatch_kb_segment_b1,
        dispatch_kb_segment_b2,
        dispatch_kb_segment_c,
    )

    company_code = str(current_user.company_id)
    run = await _load_accessible_run_or_404(
        db,
        company_code=company_code,
        run_id=run_id,
        current_user=current_user,
        write=True,
    )
    _require_run_creator(run, current_user)
    logger.info(
        "KB_RUN_RETRY_REQUEST run_id=%s connection_id=%s state=%s",
        run_id,
        run.connection_id,
        run.workflow_state,
    )
    if run.workflow_state != WorkflowState.FAILED.value:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Run in state '{run.workflow_state}' is not failed",
        )

    plan_payload = safe_json_loads(run.plan_json, default={}) or {}
    try:
        retry_result = await run_service.retry_failed_run(
            db,
            run_id=run_id,
            company_code=company_code,
            connection_id=int(run.connection_id),
        )
    except ActiveRunConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot retry failed run while another active run exists: {exc.active_run_id}",
        ) from exc
    except RetryFailedRunError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    await db.commit()
    target_state = retry_result["target_state"]
    if target_state == WorkflowState.CREATED.value:
        dispatch = await dispatch_kb_segment_a(run_id)
    elif target_state in (
        WorkflowState.SEGMENT_B1_QUEUED.value,
        WorkflowState.SEGMENT_B1_RUNNING.value,
    ):
        dispatch = await dispatch_kb_segment_b1(run_id)
    elif target_state in (
        WorkflowState.SEGMENT_B2_QUEUED.value,
        WorkflowState.SEGMENT_B2_RUNNING.value,
    ):
        dispatch = await dispatch_kb_segment_b2(
            run_id,
            changed_record_keys=plan_payload.get("pending_b2_changed_record_keys") or [],
        )
    elif target_state == WorkflowState.PUBLISH_QUEUED.value:
        dispatch = await dispatch_kb_segment_c(run_id)
    else:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Retry checkpoint '{target_state}' is not dispatchable",
        )

    logger.info(
        "KB_RUN_RETRY_DISPATCHED run_id=%s connection_id=%s failed_state=%s "
        "target_state=%s retry_attempt=%s dispatch_status=%s",
        run_id,
        run.connection_id,
        retry_result["failed_state"],
        target_state,
        retry_result["retry_attempt"],
        dispatch.get("status"),
    )

    return {
        "status": "ok",
        "action": "retry",
        "run_id": run_id,
        "workflow_state": target_state,
        "failed_state": retry_result["failed_state"],
        "resumed_from": checkpoint_for_state(target_state),
        "last_safe_checkpoint": checkpoint_for_state(target_state),
        "retry_attempt": retry_result["retry_attempt"],
        "max_retry_attempts": retry_result["max_retry_attempts"],
        "dispatch_status": dispatch["status"],
    }


@router.post("/runs/{run_id}/publish")
async def publish_governed_kb_run(
    run_id: str,
    payload: PublishKBRunRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Compatibility dispatch endpoint; canonical final review owns all decisions."""
    from knowledge_base.governance.constants import WorkflowState

    if not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access is required to dispatch publication")
    if (
        payload.approve_all
        or payload.approved_record_keys
        or payload.rejected_record_keys
        or payload.finalize_unselected_as_rejected
    ):
        raise HTTPException(
            status_code=422,
            detail=(
                "This endpoint cannot approve or reject knowledge. Submit explicit per-record "
                "decisions through /runs/{run_id}/review/submit first."
            ),
        )

    company_code = str(current_user.company_id)
    untrusted_run = await _load_accessible_run_or_404(
        db,
        company_code=company_code,
        run_id=run_id,
        current_user=current_user,
        write=True,
    )
    _require_run_creator(untrusted_run, current_user)
    _reject_if_run_cancelled(untrusted_run, action="publish")
    if untrusted_run.workflow_state != WorkflowState.PUBLISH_QUEUED.value:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Run is in '{untrusted_run.workflow_state}', expected "
                f"'{WorkflowState.PUBLISH_QUEUED.value}'. Complete canonical final review first."
            ),
        )

    from services.job_dispatcher import dispatch_kb_segment_c
    dispatch_status = "failed"
    try:
        dispatch = await dispatch_kb_segment_c(run_id)
        dispatch_status = dispatch["status"]
    except Exception:
        logger.exception("Failed to dispatch Segment C for governed run '%s'", run_id)
    return {
        "run_id": run_id,
        "workflow_state": WorkflowState.PUBLISH_QUEUED.value,
        "dispatch_status": dispatch_status,
    }


@router.post("/runs/{run_id}/cancel")
async def cancel_governed_kb_run(
    run_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Run-scoped, authorization-checked two-phase cancellation endpoint for governed KB runs.
    Creator or admin can cancel an active run.
    Idempotent if already cancel_requested or cancelled; 409 if terminal.
    """
    from knowledge_base.governance.constants import WorkflowState
    from knowledge_base.governance import run_service
    from knowledge_base.kb_logger import close_kb_run_log
    from services.job_dispatcher import cancel_governed_run_worker

    company_code = str(current_user.company_id)
    run = await _load_accessible_run_or_404(
        db,
        company_code=company_code,
        run_id=run_id,
        current_user=current_user,
        write=True,
    )
    _require_run_creator_or_admin(run, current_user)

    state = run.workflow_state
    logger.info(
        "KB_RUN_CANCEL_API_REQUEST run_id=%s connection_id=%s state=%s",
        run_id,
        run.connection_id,
        state,
    )

    # 1. Idempotency & Terminal guards
    if state == WorkflowState.CANCELLED.value:
        return _cancel_run_response(
            run,
            revoke_result="noop",
            message="Run already cancelled.",
        )

    if state == WorkflowState.CANCEL_REQUESTED.value:
        return _cancel_run_response(
            run,
            revoke_result="noop",
            message="Cancellation already in progress. Waiting for worker cleanup.",
        )

    if state in (WorkflowState.COMPLETED.value, WorkflowState.FAILED.value, WorkflowState.EXPIRED.value):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot cancel run in terminal state '{state}'",
        )

    connection_id = int(run.connection_id)

    # 2. Compare-and-set transition to CANCEL_REQUESTED
    ok, previous_state = await run_service.request_cancellation(
        db,
        run_id=run_id,
        company_code=company_code,
        connection_id=connection_id,
    )
    if not ok:
        await db.refresh(run)
        cur_st = run.workflow_state
        if cur_st == WorkflowState.CANCELLED.value:
            return _cancel_run_response(
                run,
                revoke_result="noop",
                message="Run already cancelled.",
            )
        if cur_st == WorkflowState.CANCEL_REQUESTED.value:
            return _cancel_run_response(
                run,
                revoke_result="noop",
                message="Cancellation already in progress. Waiting for worker cleanup.",
            )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot cancel run in state '{cur_st}'",
        )

    # Commit CAS transition so CANCEL_REQUESTED is durable before worker revocation
    await db.commit()
    await db.refresh(run)

    # 3. Revoke active task
    revoke_result = await cancel_governed_run_worker(run_id)
    logger.info(
        "KB_RUN_CANCEL_REVOKE_RESULT run_id=%s connection_id=%s previous_state=%s revoke_result=%s",
        run_id,
        connection_id,
        previous_state,
        revoke_result,
    )

    # 4. Immediate finalize check
    if previous_state not in run_service._WORKER_CANCEL_STATES:
        await run_service.mark_cancelled(
            db,
            run_id=run_id,
            company_code=company_code,
            connection_id=connection_id,
            reason="cancelled",
            detail="Pipeline run cancelled by user request",
            previous_state=previous_state,
        )
        await run_service.fail_run_outbox_on_cancel(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            reason="Pipeline run cancelled",
        )
        close_kb_run_log(run_id)
        await db.commit()
        await db.refresh(run)
        logger.info(
            "KB_RUN_CANCEL_API_COMPLETE run_id=%s connection_id=%s state=%s",
            run_id,
            connection_id,
            WorkflowState.CANCELLED.value,
        )

        return _cancel_run_response(
            run,
            revoke_result=revoke_result,
            message="Run cancelled.",
        )

    logger.info(
        "KB_RUN_CANCEL_API_PENDING run_id=%s connection_id=%s previous_state=%s",
        run_id,
        connection_id,
        previous_state,
    )
    return _cancel_run_response(
        run,
        revoke_result=revoke_result,
        message="Cancellation requested. Waiting for worker cleanup.",
    )


@router.delete("/runs/{run_id}/purge")
async def purge_governed_kb_run(
    run_id: str,
    confirm: bool = Query(..., description="Must be true — permanently destroys the run's MySQL rows and Qdrant points"),
    force: bool = Query(False, description="Allow purging a stale 'created' run that was never claimed by a worker"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Permanently delete every MySQL row and Qdrant point created by a governed KB
    pipeline run, so the next run for the same connection starts completely fresh.

    Safety:
      - Requires ?confirm=true (destructive, irreversible).
      - Only the run's creator may purge it.
      - Only terminal runs (completed/failed/expired) are eligible; a stale
        'created' run needs ?force=true. Active runs are rejected with 409 so a
        live worker never races a delete.
    """
    if not confirm:
        raise HTTPException(status_code=400, detail="confirm=true is required to purge a KB pipeline run")

    company_code = str(current_user.company_id)
    run = await _load_accessible_run_or_404(
        db,
        company_code=company_code,
        run_id=run_id,
        current_user=current_user,
        write=True,
    )
    _require_run_creator(run, current_user)

    from knowledge_base.governance.purge_service import (
        PurgeConflictError,
        PurgeStorageError,
        purge_run,
    )
    from knowledge_base.governance.run_service import RunNotFoundError

    try:
        result = await purge_run(
            db,
            run_id=run_id,
            company_code=company_code,
            connection_id=run.connection_id,
            force=force,
        )
    except RunNotFoundError:
        await db.rollback()
        raise HTTPException(status_code=404, detail="KB pipeline run not found") from None
    except PurgeConflictError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PurgeStorageError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=502,
            detail={
                "code": "KB_PURGE_STORAGE_FAILED",
                "store": exc.store,
                "error": exc.error,
                "message": "Persistent KB rows were not deleted. Retry after the required store recovers.",
            },
        ) from exc

    logger.info(
        "[KB] Governed run purged by user=%s company=%s run_id=%s",
        current_user.id, company_code, run_id,
    )
    return {
        "status": "purged",
        "run_id": run_id,
        "purged": result,
        "message": "Run data purged. Next run for this connection starts fresh.",
    }

@router.delete("/pipeline-status")
async def reset_kb_pipeline_status(
    connection_id: Optional[int] = Query(None, description="Connection ID of the stuck run (optional)"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Force-reset a stuck pipeline status for the authenticated user's company.

    Use this when a previous pipeline run crashed without cleaning up and
    GET /kb/run-full-pipeline returns "Pipeline already running".

    Clears both the in-memory progress dict and writes status="failed" to the
    DB so the guard lets a new run through immediately.
    """
    company_code = str(current_user.company_id)
    _conn_id = connection_id if connection_id is not None else (
        _pipeline_progress.get(company_code, {}).get("connection_id")
    )
    await _maybe_require_connection_access(db, _conn_id, current_user, write=True)

    previous_status = _pipeline_progress.get(company_code, {}).get("status", "unknown")

    # Clear in-memory guard
    if company_code in _pipeline_progress:
        _pipeline_progress[company_code]["status"] = "failed"
        _pipeline_progress[company_code]["updated_at"] = datetime.utcnow().isoformat()

    # Update DB so the cross-container guard is also cleared
    try:
        async with db_manager.SessionLocal() as _db:
            await upsert_pipeline_progress(
                _db, company_code, _conn_id or 0,
                status="failed",
                percent=_pipeline_progress.get(company_code, {}).get("percent", 0),
                step=_pipeline_progress.get(company_code, {}).get("step", 0),
            )
    except Exception as e:
        logger.warning("[KB] pipeline-status reset: DB update failed (non-fatal): %s", e)

    # Delete both Redis locks so a fresh dispatch goes through cleanly.
    _redis_lock_deleted = False
    try:
        from services.cache import redis_manager as _rm
        if _rm.redis_client is not None:
            await _rm.redis_client.delete(
                f"kb_pipeline_lock:{company_code}",
                f"kb_pipeline_running:{company_code}",
            )
            _redis_lock_deleted = True
            logger.info("[KB] pipeline-status reset: Redis locks deleted for company=%s", company_code)
    except Exception as _re:
        logger.warning("[KB] pipeline-status reset: Redis lock delete failed (non-fatal): %s", _re)

    logger.info(
        "[KB] pipeline-status force-reset by user=%s company=%s previous_status=%s redis_lock_deleted=%s",
        current_user.id, company_code, previous_status, _redis_lock_deleted,
    )
    return {
        "status": "reset",
        "company_code": company_code,
        "connection_id": _conn_id,
        "previous_status": previous_status,
        "redis_lock_deleted": _redis_lock_deleted,
        "message": "Pipeline status cleared. You can now call GET /kb/run-full-pipeline again.",
    }


@router.delete("/pipeline-data")
async def stop_and_reset_kb_pipeline(
    connection_id: Optional[int] = Query(None, description="If provided, only wipe this connection's row; otherwise wipe all rows for the company"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Stop the current KB pipeline run and wipe its persisted state so the next
    /kb/run-full-pipeline call starts from a clean slate.

    Cleared state:
      - In-memory progress dict (`_pipeline_progress[company_code]`)
      - kb_pipeline_artifacts row(s) for this company (kb_records, graph_data,
        issues_log, status fields — full row delete)
      - Redis dispatch lock (`kb_pipeline_lock:{company_code}`)

    NOT cleared:
      - Qdrant collection `knowledge_base_{company_code}` — pipeline upserts on
        re-run, so leaving it intact is safe and avoids re-embedding cost.

    Caveat: if a Celery worker is actively processing the run, this endpoint
    cannot kill the worker process. The worker will finish or error out
    naturally; any DB writes it performs after this reset will simply recreate
    the row. Run this endpoint, wait a moment, then re-trigger the pipeline.
    """
    from sqlalchemy import delete as sa_delete
    from models import KBPipelineArtifact

    company_code = str(current_user.company_id)
    await _maybe_require_connection_access(db, connection_id, current_user, write=True)

    previous_status = _pipeline_progress.get(company_code, {}).get("status", "unknown")

    # 1. Clear in-memory progress
    _pipeline_progress.pop(company_code, None)

    # 2. Delete kb_pipeline_artifacts row(s)
    rows_deleted = 0
    try:
        async with db_manager.SessionLocal() as _db:
            stmt = sa_delete(KBPipelineArtifact).where(
                KBPipelineArtifact.company_code == company_code
            )
            if connection_id is not None:
                stmt = stmt.where(KBPipelineArtifact.connection_id == connection_id)
            result = await _db.execute(stmt)
            rows_deleted = result.rowcount or 0
            await _db.commit()
    except Exception as e:
        logger.warning("[KB] pipeline-data reset: DB delete failed: %s", e)

    # 3. Delete both Redis locks so the next dispatch isn't blocked by TTL
    redis_lock_deleted = False
    try:
        from services.cache import redis_manager as _rm
        if _rm.redis_client is not None:
            await _rm.redis_client.delete(
                f"kb_pipeline_lock:{company_code}",
                f"kb_pipeline_running:{company_code}",
            )
            redis_lock_deleted = True
    except Exception as _re:
        logger.warning("[KB] pipeline-data reset: Redis lock delete failed (non-fatal): %s", _re)

    logger.info(
        "[KB] pipeline-data fresh-start by user=%s company=%s connection_id=%s "
        "previous_status=%s rows_deleted=%d redis_lock_deleted=%s",
        current_user.id, company_code, connection_id, previous_status,
        rows_deleted, redis_lock_deleted,
    )
    return {
        "status": "reset",
        "company_code": company_code,
        "connection_id": connection_id,
        "previous_status": previous_status,
        "rows_deleted": rows_deleted,
        "redis_lock_deleted": redis_lock_deleted,
        "qdrant_cleared": False,
        "message": "Pipeline state wiped. You can now call GET /kb/run-full-pipeline for a fresh run.",
    }


@router.get("/all-collections")
async def list_all_kb_collections(
    current_user: User = Depends(get_current_user),
):
    """
    List all KB collections currently in Qdrant (across all companies).

    Returns collection name, point count, and status for every
    `knowledge_base_*` collection found in the Qdrant instance.
    """
    from knowledge_base.storage.qdrant_kb_store import (
        _sanitize_collection_segment,
        get_qdrant_client_async,
    )

    try:
        client = await get_qdrant_client_async()
        company_code = str(current_user.company_id)
        company_segment = _sanitize_collection_segment(company_code)
        collection_prefix = f"knowledge_base_{company_segment}_"
        all_collections = await client.get_collections()
        kb_collections = []
        for col in all_collections.collections:
            if col.name.startswith(collection_prefix):
                scoped_connection_id = col.name.removeprefix(collection_prefix)
                try:
                    info = await client.get_collection(col.name)
                    kb_collections.append({
                        "collection_name": col.name,
                        "company_code": company_code,
                        "connection_id": scoped_connection_id,
                        "points_count": info.points_count,
                        "status": str(info.status),
                    })
                except Exception as e:
                    kb_collections.append({
                        "collection_name": col.name,
                        "company_code": company_code,
                        "connection_id": scoped_connection_id,
                        "error": str(e),
                    })

        return {
            "total_kb_collections": len(kb_collections),
            "collections": kb_collections,
        }

    except Exception as e:
        logger.exception("list_all_kb_collections failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Qdrant unavailable: {e}",
        )


@router.post("/pipeline-cancel")
async def cancel_kb_pipeline(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Request graceful cancellation of the running KB pipeline.

    Sets a Redis cancel flag that the worker picks up at the next agent
    boundary (within one agent of the request).  Also publishes a
    'cancelled' SSE event so any open SSE streams close cleanly.

    Returns immediately — the worker handles the graceful stop
    asynchronously.  Poll GET /kb/pipeline-status to confirm the status
    transitions to 'cancelled'.

    Safe to call when no pipeline is running — returns status='not_running'.
    """
    company_code = str(current_user.company_id)

    _mem = _pipeline_progress.get(company_code, {})
    _mem_running = _mem.get("status") == "running"

    # Also check DB if not in memory (post-restart scenario)
    _db_percent = 0
    if not _mem_running:
        try:
            from sqlalchemy import text as _sa_text
            async with db_manager.SessionLocal() as _cdb:
                _row = await _cdb.execute(
                    _sa_text(
                        "SELECT pipeline_status, pipeline_percent FROM kb_pipeline_artifacts "
                        "WHERE company_code = :cc ORDER BY created_at DESC LIMIT 1"
                    ),
                    {"cc": company_code},
                )
                _r = _row.fetchone()
                if _r and _r[0] == "running":
                    _mem_running = True
                    _db_percent = _r[1] or 0
        except Exception as _dbe:
            logger.debug("pipeline-cancel: DB running check failed: %s", _dbe)

    current_percent = _mem.get("percent", _db_percent)

    if not _mem_running:
        return {
            "status": "not_running",
            "company_code": company_code,
            "message": "No pipeline is currently running for this company.",
        }

    # Resolve connection_id — prefer in-memory, fall back to DB
    _conn_id = _mem.get("connection_id")
    if not _conn_id:
        try:
            from sqlalchemy import text as _sa_text2
            async with db_manager.SessionLocal() as _cdb_lookup:
                _row2 = await _cdb_lookup.execute(
                    _sa_text2(
                        "SELECT connection_id FROM kb_pipeline_artifacts "
                        "WHERE company_code = :cc AND pipeline_status = 'running' "
                        "ORDER BY updated_at DESC LIMIT 1"
                    ),
                    {"cc": company_code},
                )
                _r2 = _row2.fetchone()
                if _r2:
                    _conn_id = _r2[0] or 0
        except Exception as _le:
            logger.warning("pipeline-cancel: connection_id lookup failed: %s", _le)
    _conn_id = _conn_id or 0
    await _maybe_require_connection_access(db, _conn_id, current_user, write=True)

    logger.info("KB cancel requested  company=%s  percent=%d  connection=%s", company_code, current_percent, _conn_id)

    # 1. Set cancel flag (cooperative — worker polls at agent boundaries)
    _cancel_set = False
    try:
        from services.cache import redis_manager as _crm
        if _crm.redis_client is not None:
            await _crm.redis_client.set(f"kb_cancel_requested:{company_code}", "1", ex=3600)
            _cancel_set = True
    except Exception as _re:
        logger.warning("pipeline-cancel: Redis cancel flag failed: %s", _re)

    # 2. Kill worker immediately (SIGTERM via Celery or asyncio task.cancel())
    _worker_action = "skipped"
    try:
        from services.job_dispatcher import cancel_kb_pipeline_worker as _cancel_worker
        _worker_action = await _cancel_worker(company_code)
    except Exception as _we:
        logger.warning("pipeline-cancel: worker kill failed: %s", _we)

    # 3. Clear in-memory state and Redis locks
    _pipeline_progress.pop(company_code, None)
    try:
        from services.cache import redis_manager as _crm3
        if _crm3.redis_client is not None:
            await _crm3.redis_client.delete(
                f"kb_pipeline_lock:{company_code}",
                f"kb_pipeline_running:{company_code}",
            )
    except Exception:
        pass

    # 4. Write cancelled status to DB (force-UPDATE + upsert for robustness)
    _now_dt = datetime.utcnow()
    _db_update_ok = False
    _db_upsert_ok = False
    try:
        async with db_manager.SessionLocal() as _cdb2:
            from sqlalchemy import text as _sa_cancel_text
            await _cdb2.execute(
                _sa_cancel_text(
                    "UPDATE kb_pipeline_artifacts "
                    "SET pipeline_status = 'cancelled', "
                    "    pipeline_percent = :pct, "
                    "    pipeline_step    = :step, "
                    "    completed_at     = :now, "
                    "    updated_at       = :now "
                    "WHERE company_code = :cc "
                    "  AND pipeline_status IN ('running', 'retrying')"
                ),
                {"cc": company_code, "pct": current_percent, "step": _mem.get("step", 0), "now": _now_dt},
            )
            await _cdb2.commit()
            _db_update_ok = True
    except Exception as _dbe_upd:
        logger.warning("pipeline-cancel: DB UPDATE failed: %s", _dbe_upd)

    try:
        async with db_manager.SessionLocal() as _cdb3:
            await upsert_pipeline_progress(
                _cdb3, company_code, _conn_id,
                status="cancelled",
                percent=current_percent,
                step=_mem.get("step", 0),
                completed_at=_now_dt,
            )
        _db_upsert_ok = True
    except Exception as _dbe2:
        logger.warning("pipeline-cancel: DB upsert failed: %s", _dbe2)

    # 5. Publish cancelled SSE event so open streams close cleanly
    try:
        from services.cache import redis_manager as _crm2
        from services.kb_pipeline_pubsub import publish_kb_event as _pub
        await _pub(
            _crm2.redis_client,
            company_code,
            {"event": "cancelled", "status": "cancelled", "percent": current_percent,
             "label": f"Cancelled at {current_percent}%"},
        )
    except Exception as _pe:
        logger.warning("pipeline-cancel: SSE publish failed: %s", _pe)

    logger.info(
        "KB cancel done  company=%s  worker=%s  db_ok=%s  percent=%d",
        company_code, _worker_action, _db_update_ok and _db_upsert_ok, current_percent,
    )
    return {
        "status": "cancel_requested",
        "company_code": company_code,
        "at_percent": current_percent,
        "cancel_flag_set": _cancel_set,
        "worker_action": _worker_action,
        "message": (
            f"Pipeline cancelled at {current_percent}%. "
            "The worker has been stopped immediately. "
            "Poll GET /kb/pipeline-status to confirm."
        ),
    }


@router.post("/pipeline-retry")
async def retry_kb_pipeline(
    request: Request,
    connection_id: Optional[int] = Query(None, description="Override connection_id; falls back to last run's connection_id"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Cancel any running KB pipeline and start a fresh run.  Returns the same
    SSE stream as GET /kb/run-full-pipeline.

    Always cancels an in-progress pipeline before starting — no conflict dialog.
    connection_id falls back to the last known connection_id for this company.
    """
    company_code = str(current_user.company_id)
    progress = _pipeline_progress.get(company_code, {})
    _prev_status = progress.get("status") or "idle"

    from services.request_lifecycle_logger import get_lifecycle as _get_lc_r, LifecycleEvent as _LE_r
    from datetime import timezone as _tz_r
    _lc_r = _get_lc_r()
    if _lc_r:
        _lc_r.company_code = company_code

    # Resolve connection_id
    retry_connection_id = connection_id if connection_id is not None else progress.get("connection_id")
    await _maybe_require_connection_access(db, retry_connection_id, current_user, write=True)

    # Always kill any running worker immediately before starting fresh.
    _retry_worker_action = "skipped"
    _t_r1 = datetime.now(_tz_r.utc)
    try:
        from services.job_dispatcher import cancel_kb_pipeline_worker as _cancel_worker
        _retry_worker_action = await _cancel_worker(company_code)
        logger.info(
            "pipeline-retry: cancelled running worker via %s for company=%s",
            _retry_worker_action, company_code,
        )
    except Exception as _we:
        logger.warning("pipeline-retry: worker cancel failed (non-fatal): %s", _we)

    # Clear in-memory state and Redis locks left over from the killed run.
    # kb_cancel_requested must be deleted here: if pipeline-cancel was called
    # when no worker was alive, the flag sits in Redis (1-hr TTL) and the
    # freshly-started worker will self-cancel on its first agent_start check.
    _pipeline_progress.pop(company_code, None)
    try:
        from services.cache import redis_manager as _retry_rm
        if _retry_rm.redis_client is not None:
            await _retry_rm.redis_client.delete(
                f"kb_pipeline_lock:{company_code}",
                f"kb_pipeline_running:{company_code}",
                f"kb_cancel_requested:{company_code}",
            )
    except Exception:
        pass
    if _lc_r:
        _lc_r.add_event(_LE_r(event_type="kb_pipeline", stage_name="worker_cancel_and_cleanup",
                               start_time=_t_r1, end_time=datetime.now(_tz_r.utc),
                               input_data={"prev_status": _prev_status, "company_code": company_code},
                               output_data={"worker_action": _retry_worker_action}))

    # Always write 'cancelled' to any row still marked running (covers the case
    # where _prev_status was "idle" because _pipeline_progress was already cleared
    # by a prior pipeline-cancel call — the DB row may still say 'running').
    # Then immediately write 'retrying' + reset in-memory so polls during the
    # gap between this return and the lazy event_generator start see clean state.
    _t_r2 = datetime.now(_tz_r.utc)
    _retry_db_cancelled_ok = False
    _retry_db_retrying_ok = False
    _retry_now = datetime.utcnow()
    try:
        async with db_manager.SessionLocal() as _rcdb:
            from sqlalchemy import text as _sa_retry_cancel_text
            await _rcdb.execute(
                _sa_retry_cancel_text(
                    "UPDATE kb_pipeline_artifacts "
                    "SET pipeline_status = 'cancelled', "
                    "    completed_at    = UTC_TIMESTAMP(), "
                    "    updated_at      = UTC_TIMESTAMP() "
                    "WHERE company_code = :cc "
                    "  AND pipeline_status IN ('running', 'retrying')"
                ),
                {"cc": company_code},
            )
            await _rcdb.commit()
        _retry_db_cancelled_ok = True
        logger.info("pipeline-retry: force-UPDATE cancelled running rows  company=%s", company_code)
    except Exception as _ce:
        logger.warning("pipeline-retry: cancelled DB write failed (non-fatal): %s", _ce)

    # Always set initial retrying state — both in-memory and DB — so any status
    # poll during the lazy event_generator start-up window sees clean step=0/percent=0
    # rather than the stale cancelled row with old step/percent/started_at.
    _retry_started_at = _retry_now
    _pipeline_progress[company_code] = {
        "status": "retrying",
        "step": 0,
        "total_steps": _KB_PIPELINE_TOTAL_STEPS,
        "percent": 0,
        "event": None,
        "agent": None,
        "label": None,
        "connection_id": retry_connection_id,
        "started_at": _retry_now.isoformat(),
        "updated_at": _retry_now.isoformat(),
    }
    try:
        async with db_manager.SessionLocal() as _rdb:
            await upsert_pipeline_progress(
                _rdb, company_code, retry_connection_id or 0,
                status="retrying",
                percent=0,
                step=0,
                started_at=_retry_started_at,
            )
        _retry_db_retrying_ok = True
        logger.info(
            "pipeline-retry: status → retrying  company=%s  prev=%s",
            company_code, _prev_status,
        )
    except Exception as _re:
        logger.warning("pipeline-retry: retrying status write failed (non-fatal): %s", _re)
    if _lc_r:
        _lc_r.add_event(_LE_r(event_type="kb_pipeline", stage_name="db_status_write",
                               start_time=_t_r2, end_time=datetime.now(_tz_r.utc),
                               input_data={"connection_id": retry_connection_id, "prev_status": _prev_status},
                               output_data={"cancelled_ok": _retry_db_cancelled_ok, "retrying_ok": _retry_db_retrying_ok}))

    # force=True bypasses the conflict check in run_full_pipeline since we already
    # killed the worker above.
    if _lc_r:
        _lc_r.add_event(_LE_r(event_type="kb_pipeline", stage_name="pipeline_start",
                               start_time=datetime.now(_tz_r.utc), end_time=datetime.now(_tz_r.utc),
                               input_data={"connection_id": retry_connection_id, "force": True}))
    return await run_full_pipeline(
        request=request,
        connection_id=retry_connection_id,
        force=True,
        current_user=current_user,
        db=db,
    )


# ---------------------------------------------------------------------------
# 13. Run pipeline (sync, local files only)
# ---------------------------------------------------------------------------

@router.get("/run-pipeline")
async def run_kb_pipeline(
    current_user: User = Depends(require_admin),
):
    """
    Run the complete KB Creator pipeline (Agents 0–10, 12) synchronously against local DDL/SOP files.
    Logs real-time progress to the terminal. Returns final summary JSON.

    Requires an admin session: the endpoint drives the pipeline against the
    company's databases and returns the result.
    """
    from knowledge_base.orchestrator.run_smart_pipeline import run_smart_pipeline

    try:
        logger.info("=" * 80)
        logger.info("KB CREATOR PIPELINE STARTED")
        logger.info("=" * 80)

        ddl_path = Path(__file__).parent.parent / "knowledge_base" / "inputs" / "ddl" / "mavenerp.txt"
        sop_dir = Path(__file__).parent.parent / "knowledge_base" / "inputs" / "sop"

        logger.info(f"[INIT] Loading DDL from {ddl_path}")
        if not ddl_path.exists():
            logger.error(f"[ERROR] DDL file not found at {ddl_path}")
            return {"status": "error", "error": f"DDL file not found at {ddl_path}"}

        with open(ddl_path, "r") as f:
            ddl_content = f.read()
        logger.info(f"[INIT] DDL loaded: {len(ddl_content)} characters")

        logger.info(f"[INIT] Loading SOP files from {sop_dir}")
        sop_content = ""
        if sop_dir.exists():
            sop_files = sorted(sop_dir.glob("*.txt"))
            sop_texts = []
            for sop_file in sop_files:
                if sop_file.name != "README.txt":
                    logger.info(f"[INIT]   - Loading {sop_file.name}")
                    with open(sop_file, "r") as f:
                        sop_texts.append(f.read())
            sop_content = "\n\n---\n\n".join(sop_texts) if sop_texts else ""
        logger.info(f"[INIT] SOP loaded: {len(sop_content)} characters")

        output_dir = Path(__file__).parent.parent / "kb_artifacts" / "full_pipeline"
        output_dir.mkdir(parents=True, exist_ok=True)
        logger.info(f"[INIT] Output directory: {output_dir}")

        logger.info("=" * 80)
        logger.info("RUNNING PIPELINE: Agent 0 → Agent 1 → Agent 2 → Agent 3 → Agents 4-11 → Agent 12")
        logger.info("=" * 80)

        result = await run_smart_pipeline(
            ddl=ddl_content,
            sop=sop_content,
            kb_output_path=str(output_dir / "kboutput.json"),
            graph_output_path=str(output_dir / "graph.json"),
            issues_output_path=str(output_dir / "issueslog.json"),
        )

        logger.info("=" * 80)
        logger.info("PIPELINE EXECUTION COMPLETE")
        logger.info("=" * 80)

        validation_summary = result.get("validation_summary", {})
        logger.info(f"[SUMMARY] Total Tables: {len(result.get('tables', []))}")
        logger.info(f"[SUMMARY] Total Columns: {len(result.get('columns', []))}")
        logger.info(f"[SUMMARY] Total Relationships: {len(result.get('relationships', []))}")
        logger.info(f"[SUMMARY] Total Constraints: {len(result.get('constraints', []))}")
        logger.info(f"[SUMMARY] Total Metrics: {len(result.get('metrics', []))}")
        logger.info(f"[SUMMARY] Total Derived Logic: {len(result.get('derivedlogic', []))}")
        logger.info(f"[SUMMARY] Total Business Rules: {len(result.get('businessrules', []))}")
        logger.info(f"[SUMMARY] Total Role Mappings: {len(result.get('rolemappings', []))}")
        logger.info(f"[SUMMARY] Total Flows: {len(result.get('flows', []))}")
        logger.info(f"[SUMMARY] Total KPIs: {len(result.get('kpis', []))}")
        logger.info(f"[SUMMARY] Final KB Records: {len(result.get('knowledgebase', []))}")
        logger.info(f"[SUMMARY] Issues Log Records: {len(result.get('issueslog', []))}")
        logger.info("=" * 80)
        logger.info("OUTPUT FILES WRITTEN:")
        logger.info(f"  - {output_dir / 'kboutput.json'}")
        logger.info(f"  - {output_dir / 'graph.json'}")
        logger.info(f"  - {output_dir / 'issueslog.json'}")
        logger.info("=" * 80)

        return {
            "status": "success",
            "message": "Full pipeline executed successfully",
            "execution_summary": {
                "total_tables": len(result.get("tables", [])),
                "total_columns": len(result.get("columns", [])),
                "total_relationships": len(result.get("relationships", [])),
                "total_constraints": len(result.get("constraints", [])),
                "total_metrics": len(result.get("metrics", [])),
                "total_derived_logic": len(result.get("derivedlogic", [])),
                "total_business_rules": len(result.get("businessrules", [])),
                "total_role_mappings": len(result.get("rolemappings", [])),
                "total_flows": len(result.get("flows", [])),
                "total_kpis": len(result.get("kpis", [])),
            },
            "validation_summary": validation_summary,
            "final_kb_records": len(result.get("knowledgebase", [])),
            "issues_log_records": len(result.get("issueslog", [])),
            "output_files": {
                "kb_json": str(output_dir / "kboutput.json"),
                "graph_json": str(output_dir / "graph.json"),
                "issues_json": str(output_dir / "issueslog.json"),
            },
        }

    except Exception as e:
        logger.exception("KB pipeline execution failed")
        return {"status": "error", "error": str(e)}


# ---------------------------------------------------------------------------
# 14. Run pipeline with per-agent stats (sync, local files only)
# ---------------------------------------------------------------------------

def _group_by_table(columns: List[Dict]) -> Dict[str, int]:
    """Group columns by table name and return counts."""
    groups = {}
    for col in columns:
        table = col.get("table") or col.get("structureddata", {}).get("table", "unknown")
        groups[table] = groups.get(table, 0) + 1
    return groups


@router.get("/run-pipeline-with-stats")
async def run_kb_pipeline_with_stats(
    current_user: User = Depends(require_admin),
):
    """
    Diagnostic endpoint to run the complete KB Creator pipeline (Agents 0–10, 12)
    with detailed per-agent statistics.

    Executes all agents in sequence and captures statistics for each agent,
    showing what each agent produced and any errors encountered.
    """
    from knowledge_base.orchestrator.run_smart_pipeline import run_smart_pipeline

    try:
        logger.info("=" * 80)
        logger.info("KB CREATOR PIPELINE WITH STATS - STARTED")
        logger.info("=" * 80)

        ddl_path = Path(__file__).parent.parent / "knowledge_base" / "inputs" / "ddl" / "mavenerp.txt"
        sop_dir = Path(__file__).parent.parent / "knowledge_base" / "inputs" / "sop"

        logger.info(f"[INIT] Loading DDL from {ddl_path}")
        if not ddl_path.exists():
            logger.error(f"[ERROR] DDL file not found at {ddl_path}")
            return {"status": "error", "error": f"DDL file not found at {ddl_path}"}

        with open(ddl_path, "r") as f:
            ddl_content = f.read()
        logger.info(f"[INIT] DDL loaded: {len(ddl_content)} characters")

        logger.info(f"[INIT] Loading SOP files from {sop_dir}")
        sop_content = ""
        if sop_dir.exists():
            sop_files = sorted(sop_dir.glob("*.txt"))
            sop_texts = []
            for sop_file in sop_files:
                if sop_file.name != "README.txt":
                    logger.info(f"[INIT]   - Loading {sop_file.name}")
                    with open(sop_file, "r") as f:
                        sop_texts.append(f.read())
            sop_content = "\n\n---\n\n".join(sop_texts) if sop_texts else ""
        logger.info(f"[INIT] SOP loaded: {len(sop_content)} characters")

        output_dir = Path(__file__).parent.parent / "kb_artifacts" / "full_pipeline"
        output_dir.mkdir(parents=True, exist_ok=True)
        logger.info(f"[INIT] Output directory: {output_dir}")

        logger.info("=" * 80)
        logger.info("RUNNING PIPELINE: Agent 0 → Agent 1 → Agent 2 → Agent 3 → Agents 4-11 → Agent 12")
        logger.info("=" * 80)

        result = await run_smart_pipeline(
            ddl=ddl_content,
            sop=sop_content,
            kb_output_path=str(output_dir / "kboutput.json"),
            graph_output_path=str(output_dir / "graph.json"),
            issues_output_path=str(output_dir / "issueslog.json"),
        )

        logger.info("=" * 80)
        logger.info("PIPELINE EXECUTION COMPLETE")
        logger.info("=" * 80)

        agent_stats = {}

        agent_stats["agent0"] = {
            "name": "Capability Detector",
            "halt": result.get("halt", False),
            "error": result.get("error"),
            "capability_map": result.get("capabilitymap", {}),
        }
        logger.info(f"[Agent 0] Halt: {result.get('halt', False)}, Error: {result.get('error')}")

        tables = result.get("tables", [])
        agent_stats["agent1"] = {
            "name": "Table Parser",
            "tables_count": len(tables),
            "tables": tables,
        }
        logger.info(f"[Agent 1] Tables parsed: {len(tables)}")

        columns = result.get("columns", [])
        agent_stats["agent2"] = {
            "name": "Column Profiler",
            "columns_count": len(columns),
            "columns_by_table": _group_by_table(columns),
        }
        logger.info(f"[Agent 2] Columns profiled: {len(columns)}")

        relationships = result.get("relationships", [])
        relationships_all = result.get("relationships_all", [])
        agent_stats["agent3"] = {
            "name": "Relationship Discoverer",
            "fk_relationships": len(relationships),
            "total_relationships": len(relationships_all),
            "relationships": relationships_all,
        }
        logger.info(f"[Agent 3] FK relationships: {len(relationships)}, Total: {len(relationships_all)}")

        constraints = result.get("constraints", [])
        agent_stats["agent4"] = {
            "name": "Constraint Extractor",
            "constraints_count": len(constraints),
            "constraints": constraints,
        }
        logger.info(f"[Agent 4] Constraints extracted: {len(constraints)}")

        metrics = result.get("metrics", [])
        agent_stats["agent5"] = {
            "name": "Metric Extractor",
            "metrics_count": len(metrics),
            "metrics": metrics,
        }
        logger.info(f"[Agent 5] Metrics extracted: {len(metrics)}")

        derivedlogic = result.get("derivedlogic", [])
        agent_stats["agent6"] = {
            "name": "Derived Logic Extractor",
            "derived_logic_count": len(derivedlogic),
            "derived_logic": derivedlogic,
        }
        logger.info(f"[Agent 6] Derived logic extracted: {len(derivedlogic)}")

        businessrules = result.get("businessrules", [])
        agent_stats["agent7"] = {
            "name": "Business Rule Codifier",
            "business_rules_count": len(businessrules),
            "business_rules": businessrules,
        }
        logger.info(f"[Agent 7] Business rules extracted: {len(businessrules)}")

        rolemappings = result.get("rolemappings", [])
        agent_stats["agent8"] = {
            "name": "Role Mapper",
            "role_mappings_count": len(rolemappings),
            "role_mappings": rolemappings,
        }
        logger.info(f"[Agent 8] Role mappings extracted: {len(rolemappings)}")

        flows = result.get("flows", [])
        agent_stats["agent9"] = {
            "name": "Flow Extractor",
            "flows_count": len(flows),
            "flows": flows,
        }
        logger.info(f"[Agent 9] Flows extracted: {len(flows)}")

        kpis = result.get("kpis", [])
        agent_stats["agent10"] = {
            "name": "KPI Builder",
            "kpis_count": len(kpis),
            "kpis": kpis,
        }
        logger.info(f"[Agent 10] KPIs built: {len(kpis)}")


        knowledgebase = result.get("knowledgebase", [])
        review_records = result.get("review_records", [])
        issueslog = result.get("issueslog", [])
        validation_summary = result.get("validation_summary", {})
        agent_stats["agent12"] = {
            "name": "Validation Authority",
            "accepted_records": len(knowledgebase),
            "review_records": len(review_records),
            "rejected_records": len(issueslog),
            "validation_summary": validation_summary,
        }
        logger.info(f"[Agent 12] Accepted: {len(knowledgebase)}, Review: {len(review_records)}, Rejected: {len(issueslog)}")

        logger.info("=" * 80)
        logger.info("OUTPUT FILES WRITTEN:")
        logger.info(f"  - {output_dir / 'kboutput.json'}")
        logger.info(f"  - {output_dir / 'graph.json'}")
        logger.info(f"  - {output_dir / 'issueslog.json'}")
        logger.info("=" * 80)

        return {
            "status": "success",
            "message": "Full pipeline executed with per-agent statistics",
            "agent_statistics": agent_stats,
            "final_summary": {
                "total_tables": len(tables),
                "total_columns": len(columns),
                "total_relationships": len(relationships_all),
                "total_constraints": len(constraints),
                "total_metrics": len(metrics),
                "total_derived_logic": len(derivedlogic),
                "total_business_rules": len(businessrules),
                "total_role_mappings": len(rolemappings),
                "total_flows": len(flows),
                "total_kpis": len(kpis),
                "final_kb_records": len(knowledgebase),
                "review_records": len(review_records),
                "rejected_records": len(issueslog),
            },
            "output_files": {
                "kb_json": str(output_dir / "kboutput.json"),
                "graph_json": str(output_dir / "graph.json"),
                "issues_json": str(output_dir / "issueslog.json"),
            },
        }

    except Exception as e:
        logger.exception("KB pipeline with stats execution failed")
        return {"status": "error", "error": str(e)}
