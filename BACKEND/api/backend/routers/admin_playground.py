from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
from io import BytesIO
from math import ceil
from pathlib import Path
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from langgraph.types import Command
from sqlalchemy import func, or_, select, inspect as sqlalchemy_inspect
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from config.database import get_db
from core.dependencies import get_current_user
from models import (
    AdminQueryTrainingExample,
    ChatMessage,
    ChatSession,
    CompanyConfig,
    CompanyConfigDocument,
    Connection,
    ConnectionTablePreference,
    TableInfo,
    User,
    UserPersonaPreference,
)
from routers.ai_engine import _execute_sql_for_ai_workflow
from routers.connections import (
    _build_connection_table_context_response,
    _filter_by_table_name,
    _list_accessible_connections,
    _parse_connection_request,
    _paginate_items,
    _raise_if_document_sql_unsupported,
    _split_table_context_payload,
    _update_proxy_connection,
)
from utils.permissions import calculate_connection_permission
from schemas import (
    AdminPlaygroundConnectionResponse,
    AdminPlaygroundDocumentEntry,
    AdminPlaygroundKnowledgeFileExtractResponse,
    AdminPlaygroundKnowledgeFileResponse,
    AdminPlaygroundSavedKnowledgeEntry,
    AdminPlaygroundSavedKnowledgeResponse,
    AdminPlaygroundTrainingSearchResponse,
    AdminPlaygroundTrainingSearchResult,
    AdminPlaygroundSystemContextEntry,
    AdminQueryPlaygroundConnectionContextResponse,
    AdminQueryPlaygroundRunRequest,
    AdminQueryPlaygroundRunResponse,
    AdminQueryPlaygroundSqlPreviewResponse,
    AdminQueryPlaygroundStepResponse,
    AdminQueryPlaygroundTestResponse,
    AdminQueryTrainingExampleCreateRequest,
    AdminQueryTrainingExampleListResponse,
    AdminQueryTrainingExampleResponse,
    AdminQueryTrainingExampleUpdateRequest,
    AgentQueryRequest,
    PlaygroundQueryRequest,
    ConnectionResponse,
    ConnectionSchemaRefreshDispatchResponse,
    ConnectionSchemaRefreshStatusResponse,
    ConnectionTableContextResponse,
    ConnectionTableRecommendationListResponse,
    ConnectionTableSelectionUpdateRequest,
)
from services.connection_metadata_service import (
    ensure_connection_table_metadata,
    refresh_connection_table_metadata_from_source,
)
from services.job_dispatcher import dispatch_connection_schema_refresh
from services.schema_refresh_jobs import get_schema_refresh_job
from services.query_playground_service import (
    deserialize_training_payload_snapshot,
    extract_training_snapshot_context,
    format_admin_query_examples_context,
    get_relevant_admin_query_examples,
    merge_training_payload_snapshot,
    serialize_training_payload_snapshot,
)
from services.s3_storage import ALLOWED_DOC_EXTENSIONS
from services.table_recommendation_service import (
    apply_connection_table_selection,
    get_connection_table_preferences,
    refresh_connection_table_preferences,
)
from services.sql_guardrails import validate_sql_query
from services.tres_proxy import is_remote_query_proxy_connection
from services.vector_db import extract_docx, extract_pdf, process_unstructured_text
from utils.report_helpers import convert_decimals_for_json
from utils.encryption import encrypt_password

from nlsql.graph import get_graph
from nlsql.streaming import stream_graph_events
from nlsql.state import NLSQLState
from nlsql.fallback.fresh_reset import fresh_query_fallback_defaults
from nlsql.agent_core.tools import register_langchain_db
from nlsql.agent_core.memory import load_context, persist_user_turn
from services.session_memory import session_memory_service
from services.agent_connection_utils import ensure_connection_pool_and_langchain_db
from services.duckdb_source_executor import source_from_connection
from services.schema_cache import get_cached_table_names
from services.table_recommendation_service import get_effective_table_names
from services.feedback_rules import get_relevant_rules
from services.chat_history_service import get_summarized_history
from core.maven_db_guard import (
    format_maven_db_restricted_sse_event,
    resolve_maven_db_restriction,
)

try:
    from openpyxl import load_workbook
except Exception:  # pragma: no cover - import safety
    load_workbook = None


router = APIRouter(tags=["Admin Query Playground"])
_log = logging.getLogger(__name__)
_PLAYGROUND_KB_MAX_FILES = 5
_PLAYGROUND_KB_MAX_ENTRIES_PER_FILE = 6
_PLAYGROUND_KB_PREVIEW_CHARS = 600


def _maven_restricted_sse_or_none(exc: BaseException) -> Optional[str]:
    """Return the canonical restricted SSE event when ``exc`` is a Maven cutoff error."""
    if resolve_maven_db_restriction(exc) is None:
        return None
    return format_maven_db_restricted_sse_event()


_SQL_TABLE_PATTERN = re.compile(
    r'(?:FROM|JOIN)\s+(?:`|"|\')?(?:[A-Za-z0-9_]+\.)?([A-Za-z0-9_]+)(?:`|"|\')?',
    re.IGNORECASE,
)
_SQL_JOIN_PATTERN = re.compile(
    r'\bJOIN\s+(?:`|"|\')?(?:[A-Za-z0-9_]+\.)?([A-Za-z0-9_]+)(?:`|"|\')?(?:\s+(?:AS\s+)?[A-Za-z0-9_]+)?\s+ON\s+(.+?)(?=\bJOIN\b|\bWHERE\b|\bGROUP BY\b|\bORDER BY\b|\bHAVING\b|\bLIMIT\b|$)',
    re.IGNORECASE | re.DOTALL,
)


def _safe_user_id(current_user: User) -> int:
    """
    Extract `current_user.id` without triggering async lazy-loading.
    We use SQLAlchemy instance identity state (doesn't need a DB roundtrip).
    """
    state = sqlalchemy_inspect(current_user)
    identity = getattr(state, "identity", None) or None
    # identity is usually like: (id,)
    if identity and isinstance(identity, tuple) and identity[0] is not None:
        return int(identity[0])

    # Fallback: direct attribute access (may still be safe if already loaded).
    try:
        return int(getattr(current_user, "id"))
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Current user id not available in async context: {exc}",
        ) from exc


def _resolve_admin_scope_company_code(
    *,
    current_user: User,
    company_code: Optional[str],
) -> Optional[str]:
    if not current_user.has_playground_access():
        raise HTTPException(status_code=403, detail="Admin access required")

    requested = (company_code or "").strip() or None
    current_company = (current_user.company_id or "").strip() or None

    if current_user.is_superadmin():
        if requested:
            return requested
        return None

    # Both regular admins and RBAC-granted users are scoped to their own company
    if requested and requested != current_company:
        raise HTTPException(status_code=403, detail="You can only access your own company scope")

    if not current_company:
        raise HTTPException(status_code=400, detail="Current user is not assigned to a company")
    return current_company


async def _fetch_scoped_connection_row(
    *,
    db: AsyncSession,
    current_user: User,
    connection_id: int,
    company_code: Optional[str] = None,
    owned_only: bool = True,
):
    scoped_company_code = _resolve_admin_scope_company_code(
        current_user=current_user,
        company_code=company_code,
    )

    owner = aliased(User)
    result = await db.execute(
        select(Connection, owner.name, owner.email, owner.company_id)
        .outerjoin(owner, owner.id == Connection.user_id)
        .where(
            Connection.id == connection_id,
            Connection.is_deleted == 0,
        )
    )
    row = result.first()
    if not row:
        raise HTTPException(status_code=404, detail="Connection not found")

    connection, owner_name, owner_email, owner_company_id = row
    if scoped_company_code is not None and owner_company_id != scoped_company_code:
        raise HTTPException(status_code=403, detail="You can only access connections within your company scope")
    if current_user.is_superadmin():
        return row

    is_owner = int(getattr(connection, "user_id", 0) or 0) == _safe_user_id(current_user)
    if is_owner:
        return row

    # Admins see the full company connection pool (mirrors GET /connections).
    effective_owned_only = owned_only and not current_user.is_admin()
    if effective_owned_only:
        raise HTTPException(status_code=404, detail="Connection not found")

    permission = await calculate_connection_permission(current_user, connection, db)
    if not permission:
        raise HTTPException(status_code=404, detail="Connection not found")

    return row


async def _resolve_playground_connection(
    *,
    db: AsyncSession,
    current_user: User,
    connection_id: int,
    company_code: Optional[str] = None,
    owned_only: bool = True,
) -> Connection:
    connection, _, _, _ = await _fetch_scoped_connection_row(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
        company_code=company_code,
        owned_only=owned_only,
    )
    return connection


def _build_admin_connection_response(
    *,
    connection: Connection,
    owner_name: Optional[str],
    owner_email: Optional[str],
    approved_training_count: int = 0,
) -> AdminPlaygroundConnectionResponse:
    base = ConnectionResponse.from_orm(connection, permission="delete")
    return AdminPlaygroundConnectionResponse(
        id=base.id,
        type=base.type,
        connectionName=base.connectionName,
        host=base.host,
        port=base.port,
        database=base.database,
        username=base.username,
        user_id=base.user_id,
        isConnected=base.isConnected,
        schema_name=base.schema_name,
        role_permissions=base.role_permissions,
        owner_name=owner_name,
        owner_email=owner_email,
        approved_training_count=approved_training_count,
        can_edit=True,
        ingest_job_id=base.ingest_job_id,
        ingest_status=base.ingest_status,
        ingest_percent=base.ingest_percent,
        ingest_step=base.ingest_step,
        chunk_count=base.chunk_count,
        error=base.error,
    )


def _parse_agent_stream_events(raw_chunk: Any) -> List[Dict[str, Any]]:
    if isinstance(raw_chunk, bytes):
        chunk_text = raw_chunk.decode("utf-8", errors="ignore")
    else:
        chunk_text = str(raw_chunk)

    events: List[Dict[str, Any]] = []
    for block in chunk_text.split("\n\n"):
        line = block.strip()
        if not line.startswith("data:"):
            continue
        payload = line[len("data:"):].strip()
        if not payload:
            continue
        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            events.append(parsed)
    return events


def _compact_playground_steps(
    steps: List[AdminQueryPlaygroundStepResponse],
) -> List[AdminQueryPlaygroundStepResponse]:
    compacted: List[AdminQueryPlaygroundStepResponse] = []
    for step in steps:
        if (
            compacted
            and step.step_type == "thought_token"
            and compacted[-1].step_type == "thought_token"
            and compacted[-1].step == step.step
            and compacted[-1].phase == step.phase
        ):
            merged_message = f"{compacted[-1].message}{step.message}"
            compacted[-1] = AdminQueryPlaygroundStepResponse(
                step=compacted[-1].step,
                message=merged_message,
                is_final=compacted[-1].is_final or step.is_final,
                step_type=compacted[-1].step_type,
                phase=compacted[-1].phase,
                status=compacted[-1].status or step.status,
                detail=compacted[-1].detail or step.detail,
                payload=compacted[-1].payload or step.payload,
                pipeline_summary=compacted[-1].pipeline_summary or step.pipeline_summary,
                response_type=compacted[-1].response_type or step.response_type,
                content=(compacted[-1].content or "") + (step.content or ""),
            )
            continue
        compacted.append(step)
    return compacted


def _build_training_example_response(
    example: AdminQueryTrainingExample,
    *,
    connection_name: Optional[str],
    created_by_name: Optional[str],
    approved_by_name: Optional[str],
) -> AdminQueryTrainingExampleResponse:
    response_payload = deserialize_training_payload_snapshot(example.response_payload)
    context_kb, database_kb, context_kb_files, database_kb_files, associated_outputs = extract_training_snapshot_context(response_payload)
    return AdminQueryTrainingExampleResponse(
        id=example.id,
        company_id=example.company_id,
        connection_id=example.connection_id,
        connection_name=connection_name,
        label=example.label,
        question=example.question,
        sql_query=example.sql_query,
        context_kb=context_kb,
        database_kb=database_kb,
        context_kb_files=context_kb_files,
        database_kb_files=database_kb_files,
        associated_outputs=associated_outputs,
        response_type=example.response_type,
        response_content=example.response_content,
        response_payload=response_payload,
        approval_notes=example.approval_notes,
        is_active=bool(example.is_active),
        created_by_user_id=example.created_by_user_id,
        created_by_name=created_by_name,
        approved_by_user_id=example.approved_by_user_id,
        approved_by_name=approved_by_name,
        approved_at=example.approved_at,
        created_at=example.created_at,
        updated_at=example.updated_at,
    )


def _extract_sql_query_from_steps(
    *,
    steps: List[AdminQueryPlaygroundStepResponse],
    fallback_payload: Optional[Dict[str, Any]],
) -> Optional[str]:
    for step in reversed(steps):
        if isinstance(step, dict):
            raw_payload = step.get("payload")
        else:
            raw_payload = step.payload
        payload = raw_payload if isinstance(raw_payload, dict) else None
        sql_query = (payload or {}).get("sql_query")
        if isinstance(sql_query, str) and sql_query.strip():
            return sql_query.strip()
    payload_sql = (fallback_payload or {}).get("sql_query")
    if isinstance(payload_sql, str) and payload_sql.strip():
        return payload_sql.strip()
    return None


def _normalize_nonempty_strings(values: Optional[List[Any]]) -> List[str]:
    normalized: List[str] = []
    for value in values or []:
        text = str(value or "").strip()
        if text:
            normalized.append(text)
    return normalized


def _normalize_kb_file_metadata(items: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    normalized: List[Dict[str, Any]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        file_name = str(item.get("file_name") or "").strip()
        if not file_name:
            continue
        entries = _normalize_nonempty_strings(item.get("entries") if isinstance(item.get("entries"), list) else [])
        normalized.append(
            {
                "file_name": file_name,
                "kb_type": str(item.get("kb_type") or "").strip() or None,
                "entry_count": int(item.get("entry_count") or len(entries)),
                "entries": entries[:3],
                "text_preview": str(item.get("text_preview") or "").strip()[:300] or None,
            }
        )
    return normalized


def _extract_step_pipeline_summary(
    steps: List[AdminQueryPlaygroundStepResponse],
) -> Dict[str, Any]:
    for step in reversed(steps):
        if isinstance(step, dict):
            pipeline_summary = step.get("pipeline_summary")
        else:
            pipeline_summary = step.pipeline_summary
        if isinstance(pipeline_summary, dict) and pipeline_summary:
            return dict(pipeline_summary)
    return {}


def _extract_tables_used_from_sql(sql_query: str) -> List[str]:
    tables: List[str] = []
    seen = set()
    for match in _SQL_TABLE_PATTERN.findall(sql_query or ""):
        table_name = str(match or "").strip().strip("`").strip('"').strip("'")
        normalized = table_name.lower()
        if not table_name or normalized in seen:
            continue
        seen.add(normalized)
        tables.append(table_name)
    return tables


def _extract_join_details_from_sql(sql_query: str) -> List[Dict[str, Any]]:
    join_details: List[Dict[str, Any]] = []
    for table_name, condition in _SQL_JOIN_PATTERN.findall(sql_query or ""):
        cleaned_table = str(table_name or "").strip().strip("`").strip('"').strip("'")
        cleaned_condition = " ".join(str(condition or "").split())
        if not cleaned_table:
            continue
        join_details.append(
            {
                "table": cleaned_table,
                "condition": cleaned_condition or None,
                "reason": (
                    f"Joined `{cleaned_table}` using the SQL ON condition"
                    + (f" `{cleaned_condition}`." if cleaned_condition else ".")
                ),
            }
        )
    return join_details


def _extract_logic_applied_from_sql(sql_query: str) -> List[str]:
    lower_sql = (sql_query or "").lower()
    logic_applied: List[str] = []
    if " join " in lower_sql:
        logic_applied.append("Combined related tables with JOIN clauses")
    if " where " in lower_sql:
        logic_applied.append("Filtered rows with WHERE conditions")
    if " group by " in lower_sql:
        logic_applied.append("Grouped rows for aggregation")
    if " order by " in lower_sql:
        logic_applied.append("Sorted the result set")
    if " limit " in lower_sql:
        logic_applied.append("Limited the result size for safe preview")
    if " distinct " in lower_sql:
        logic_applied.append("Removed duplicate rows with DISTINCT")
    if " count(" in lower_sql:
        logic_applied.append("Calculated a count metric")
    if " sum(" in lower_sql:
        logic_applied.append("Calculated totals with SUM")
    if " avg(" in lower_sql:
        logic_applied.append("Calculated averages with AVG")
    if " min(" in lower_sql or " max(" in lower_sql:
        logic_applied.append("Calculated extreme values with MIN/MAX")
    if " case " in lower_sql:
        logic_applied.append("Applied conditional business logic with CASE")
    return logic_applied


async def _fetch_table_descriptions_for_connection(
    db: AsyncSession,
    connection_id: int,
) -> Dict[str, str]:
    """Return a mapping of table_name -> description for all tables in a connection."""
    result = await db.execute(
        select(TableInfo.table_name, TableInfo.description)
        .where(
            TableInfo.connection_id == connection_id,
            TableInfo.description.isnot(None),
            TableInfo.description != "",
        )
    )
    return {
        str(row.table_name): str(row.description).strip()
        for row in result.all()
        if str(row.description or "").strip()
    }


def _confidence_label_for_score(score: int) -> str:
    if score >= 80:
        return "HIGH"
    if score >= 55:
        return "MEDIUM"
    return "LOW"


def _build_documents_context_used(
    *,
    context_kb_files: Optional[List[Dict[str, Any]]] = None,
    database_kb_files: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    documents: List[Dict[str, Any]] = []
    for item in _normalize_kb_file_metadata(context_kb_files):
        documents.append(
            {
                "file_name": item["file_name"],
                "kb_type": item.get("kb_type") or "context",
                "entry_count": item.get("entry_count", 0),
                "summary": item.get("text_preview") or "Context KB document supplied for this test.",
            }
        )
    for item in _normalize_kb_file_metadata(database_kb_files):
        documents.append(
            {
                "file_name": item["file_name"],
                "kb_type": item.get("kb_type") or "database",
                "entry_count": item.get("entry_count", 0),
                "summary": item.get("text_preview") or "Database KB document supplied for this test.",
            }
        )
    return documents


def _coerce_connection_context_payload(
    value: Any,
) -> AdminQueryPlaygroundConnectionContextResponse:
    if isinstance(value, AdminQueryPlaygroundConnectionContextResponse):
        return value
    if isinstance(value, dict):
        return AdminQueryPlaygroundConnectionContextResponse(**value)
    return AdminQueryPlaygroundConnectionContextResponse()


async def _get_or_create_playground_session(
    db: AsyncSession,
    session_id: Optional[int],
    user_id: int,
    connection_id: int,
) -> int:
    """Return existing session_id or create a new ChatSession for the playground."""
    if session_id:
        result = await db.execute(
            select(ChatSession.id).where(ChatSession.id == session_id)
        )
        if result.scalar_one_or_none() is not None:
            return session_id
    session_name = f"Playground — connection {connection_id}"
    new_session = ChatSession(
        user_id=user_id,
        connection_id=connection_id,
        session_name=session_name,
        is_active=1,
        is_playground=1,
    )
    db.add(new_session)
    await db.flush()
    return new_session.id


async def _save_playground_turn(
    db: AsyncSession,
    session_id: int,
    connection_id: int,
    user_message: str,
    ai_reply: str,
) -> None:
    """Persist a user+assistant turn to chat_messages for history retrieval."""
    db.add(ChatMessage(
        session_id=session_id,
        connection_id=connection_id,
        message_type="user",
        content=user_message,
    ))
    db.add(ChatMessage(
        session_id=session_id,
        connection_id=connection_id,
        message_type="assistant",
        content=ai_reply,
    ))
    await db.commit()


def _compute_confidence(
    *,
    validation_result: Dict[str, Any],
    tables_used: List[str],
    table_descriptions: Optional[Dict[str, str]],
    context_for_connection: AdminQueryPlaygroundConnectionContextResponse,
    row_count: Optional[int] = None,
) -> Dict[str, Any]:
    """Compute a confidence score with a per-factor breakdown.

    Factors and their max points:
      sql_valid              +30  SQL passes read-only guardrail check
      tables_identified      +15  At least one table was found in the SQL
      tables_have_metadata   +15  At least one used table has a stored description
      schema_context         +15  Connection has selected/configured tables
      kb_or_training         +10  KB entries or approved training examples are present
      returned_data          +15  The query produced at least one result row
    """
    factors: List[Dict[str, Any]] = []

    def _factor(key: str, label: str, points: int, passed: bool, note: str = "") -> None:
        factors.append({
            "key": key,
            "label": label,
            "points": points if passed else 0,
            "max_points": points,
            "passed": passed,
            "note": note,
        })

    sql_valid = bool(validation_result.get("valid"))
    _factor(
        "sql_valid", "SQL passes guardrail checks", 30, sql_valid,
        "Query is a safe read-only SELECT." if sql_valid else (validation_result.get("error") or "Query failed guardrails."),
    )

    has_tables = bool(tables_used)
    _factor(
        "tables_identified", "Tables identified in query", 15, has_tables,
        f"Tables referenced: {', '.join(tables_used)}." if has_tables else "No tables could be extracted from the SQL.",
    )

    descriptions_map = table_descriptions or {}
    tables_with_desc = [
        t for t in tables_used
        if descriptions_map.get(t) or descriptions_map.get(t.lower())
    ]
    has_metadata = bool(tables_with_desc)
    _factor(
        "tables_have_metadata", "Used tables have stored descriptions", 15, has_metadata,
        f"{len(tables_with_desc)} of {len(tables_used)} table(s) have descriptions." if has_tables else "No tables to check.",
    )

    has_schema = bool(context_for_connection.selected_table_count)
    _factor(
        "schema_context", "Schema context configured", 15, has_schema,
        f"{context_for_connection.selected_table_count} table(s) selected for this connection." if has_schema else "No tables selected for context.",
    )

    has_kb = bool(context_for_connection.approved_training_count)
    kb_note = (
        f"{context_for_connection.approved_training_count} approved training example(s) available."
        if has_kb else "No approved training examples configured."
    )
    _factor("kb_or_training", "KB or training context available", 10, has_kb, kb_note)

    has_rows = row_count is not None and row_count > 0
    _factor(
        "returned_data", "Query returned result rows", 15, has_rows,
        f"{row_count} row(s) returned." if row_count is not None else "Result size unknown (SQL-only mode).",
    )

    score = min(sum(f["points"] for f in factors), 100)
    return {
        "score": score,
        "label": _confidence_label_for_score(score),
        "factors": factors,
    }


def _build_playground_result_summary(
    *,
    title: Optional[str],
    preview_rows: List[Dict[str, Any]],
    validation_result: Dict[str, Any],
    tables_used: List[str],
    context_for_connection: AdminQueryPlaygroundConnectionContextResponse,
    pipeline_summary: Dict[str, Any],
    row_count: Optional[int] = None,
    columns: Optional[List[str]] = None,
    table_descriptions: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    context_for_connection = _coerce_connection_context_payload(context_for_connection)
    confidence = _compute_confidence(
        validation_result=validation_result,
        tables_used=tables_used,
        table_descriptions=table_descriptions,
        context_for_connection=context_for_connection,
        row_count=row_count,
    )

    return {
        "confidence_score": confidence["score"],
        "confidence_label": confidence["label"],
        "title": title or "Query Results",
        "preview_rows": list(preview_rows[:3]),
        "context_size": {
            "selected_table_count": context_for_connection.selected_table_count,
            "approved_training_count": context_for_connection.approved_training_count,
            "summary": context_for_connection.scope_summary,
        },
        "guardrail_status": "passed" if validation_result.get("valid") else "failed",
    }


def _build_playground_explanation(
    *,
    sql_query: str,
    tables_used: List[str],
    context_for_connection: AdminQueryPlaygroundConnectionContextResponse,
    ai_summary: Optional[str] = None,
    validation_result: Optional[Dict[str, Any]] = None,
    table_descriptions: Optional[Dict[str, str]] = None,
    row_count: Optional[int] = None,
) -> Dict[str, Any]:
    context_for_connection = _coerce_connection_context_payload(context_for_connection)
    join_details = _extract_join_details_from_sql(sql_query)
    join_table_names = {str(j.get("table", "")).lower() for j in join_details}
    enriched_tables = [
        {
            "table_name": table,
            "description": (table_descriptions or {}).get(table) or (table_descriptions or {}).get(table.lower()) or None,
            "role": "joined" if table.lower() in join_table_names else "primary",
        }
        for table in tables_used
    ]
    confidence = _compute_confidence(
        validation_result=validation_result or {},
        tables_used=tables_used,
        table_descriptions=table_descriptions,
        context_for_connection=context_for_connection,
        row_count=row_count,
    )
    return {
        "tables_used": enriched_tables,
        "confidence": confidence,
        "logic_applied": _extract_logic_applied_from_sql(sql_query),
        "join_details": join_details,
        "join_reasoning": (
            "The query combines related tables using explicit ON conditions."
            if join_details
            else None
        ),
        "context_size": {
            "tables_used_in_query": tables_used,
            "scope_summary": context_for_connection.scope_summary,
        },
        "guardrails": {
            "read_only_only": True,
            "valid": bool((validation_result or {}).get("valid")),
            "message": (
                "Query passed guardrail checks — safe read-only SELECT."
                if (validation_result or {}).get("valid", True)
                else f"Blocked: {validation_result.get('error')}. {validation_result.get('suggestion')}"
            ),
        },
        "ai_summary": ai_summary,
    }


_PLAYGROUND_SESSION_TABLES_TTL = 86_400  # 24 hours


async def _get_session_table_selection(session_id: Optional[int]) -> Optional[List[str]]:
    """Return session-scoped selected tables from Redis, or None if not set."""
    if not session_id:
        return None
    from services.cache import redis_manager
    client = redis_manager.redis_client
    if not client:
        return None
    try:
        raw = await client.get(f"playground_tables:{session_id}")
        return json.loads(raw) if raw is not None else None
    except Exception:
        return None


async def _set_session_table_selection(session_id: Optional[int], tables: List[str]) -> None:
    """Persist session-scoped selected tables to Redis (TTL 24h)."""
    if not session_id:
        return
    from services.cache import redis_manager
    client = redis_manager.redis_client
    if not client:
        return
    try:
        await client.setex(
            f"playground_tables:{session_id}",
            _PLAYGROUND_SESSION_TABLES_TTL,
            json.dumps(sorted(tables)),
        )
    except Exception:
        pass


async def _get_playground_context(session_id: Optional[int]) -> Optional[Dict[str, Any]]:
    """Load previous query context (grounded tables + query summary) for follow-up resolution."""
    if not session_id:
        return None
    from services.cache import redis_manager
    client = redis_manager.redis_client
    if not client:
        return None
    try:
        raw = await client.get(f"playground_ctx:{session_id}")
        return json.loads(raw) if raw is not None else None
    except Exception:
        return None


async def _set_playground_context(session_id: Optional[int], ctx: Dict[str, Any]) -> None:
    """Persist query context (grounded tables + query summary) for follow-up resolution (TTL 24h)."""
    if not session_id:
        return
    from services.cache import redis_manager
    client = redis_manager.redis_client
    if not client:
        return
    try:
        await client.setex(
            f"playground_ctx:{session_id}",
            _PLAYGROUND_SESSION_TABLES_TTL,
            json.dumps(ctx),
        )
    except Exception:
        pass


async def _build_connection_context_payload(
    *,
    db: AsyncSession,
    user_id: int,
    connection_id: int,
    session_id: Optional[int] = None,
) -> AdminQueryPlaygroundConnectionContextResponse:
    session_tables = await _get_session_table_selection(session_id)
    if session_tables is not None:
        selected_tables = sorted(session_tables)
    else:
        preferences = await get_connection_table_preferences(
            db,
            user_id=user_id,
            connection_id=connection_id,
        )
        selected_tables = sorted(
            {
                str(item.get("table_name")).strip()
                for item in preferences
                if item.get("is_selected") and str(item.get("table_name") or "").strip()
            }
        )
    count_result = await db.execute(
        select(func.count(AdminQueryTrainingExample.id)).where(
            AdminQueryTrainingExample.connection_id == connection_id,
            AdminQueryTrainingExample.is_active == 1,
        )
    )
    approved_training_count = int(count_result.scalar() or 0)
    return AdminQueryPlaygroundConnectionContextResponse(
        selected_tables=selected_tables,
        approved_training_count=approved_training_count,
        selected_table_count=len(selected_tables),
        scope_summary=f"{len(selected_tables)} selected tables, {approved_training_count} approved examples",
    )


def _normalize_playground_kb_type(value: str) -> str:
    normalized = str(value or "").strip().lower()
    if normalized in {"context", "context_kb", "business"}:
        return "context"
    if normalized in {"database", "database_kb", "schema"}:
        return "database"
    raise HTTPException(status_code=400, detail="kb_type must be either 'context' or 'database'.")


def _extract_spreadsheet_text(content: bytes) -> str:
    if load_workbook is None:
        raise HTTPException(status_code=500, detail="Spreadsheet KB extraction is unavailable on this runtime.")
    workbook = load_workbook(BytesIO(content), data_only=True, read_only=True)
    lines: List[str] = []
    for sheet in workbook.worksheets[:3]:
        lines.append(f"[Sheet: {sheet.title}]")
        for row in sheet.iter_rows(max_row=200, max_col=20, values_only=True):
            values = [str(cell).strip() for cell in row if cell is not None and str(cell).strip()]
            if values:
                lines.append(" | ".join(values))
    return "\n".join(lines)


def _extract_playground_kb_entries(
    *,
    filename: str,
    content: bytes,
) -> tuple[List[str], Optional[str]]:
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_DOC_EXTENSIONS:
        allowed = ", ".join(sorted(e.lstrip(".") for e in ALLOWED_DOC_EXTENSIONS))
        raise HTTPException(status_code=400, detail=f"Unsupported file type. Allowed: {allowed}")

    if ext == ".pdf":
        text = extract_pdf(content)
    elif ext in {".doc", ".docx"}:
        text = extract_docx(content)
    elif ext == ".xlsx":
        text = _extract_spreadsheet_text(content)
    else:
        text = content.decode("utf-8", errors="ignore")

    normalized_text = (text or "").strip()
    if not normalized_text:
        return [], None

    chunks = process_unstructured_text(normalized_text, ext.lstrip("."))
    entries = [
        str(chunk.get("text") or "").strip()
        for chunk in chunks
        if str(chunk.get("text") or "").strip()
    ][: _PLAYGROUND_KB_MAX_ENTRIES_PER_FILE]
    preview = normalized_text[:_PLAYGROUND_KB_PREVIEW_CHARS] or None
    return entries, preview


def _map_stream_event_to_playground_step(
    event: Dict[str, Any],
    step_counter: List[int],
) -> Optional["AdminQueryPlaygroundStepResponse"]:
    """Map a parsed SSE event from stream_graph_events pranay to AdminQueryPlaygroundStepResponse."""

    event_type = str(event.get("type") or "")

    if event_type in ("complete", "reasoning_start"):
        return None
    if event_type.startswith("insights_"):
        return None

    step_counter[0] += 1
    step_num = step_counter[0]
    node = str(event.get("node") or "")

    # ── Node complete status ───────────────────────────────────────────────
    if event_type == "node_complete":
        return AdminQueryPlaygroundStepResponse(
            step=step_num,
            message=str(event.get("message") or f"{node} complete"),
            is_final=False,
            step_type="status",
            phase=node,
            status="done",
        )

    # ── Reasoning / thought tokens ──────────────────────────────────────────
    if event_type == "thinking":
        msg = str(event.get("message") or "")
        return AdminQueryPlaygroundStepResponse(
            step=step_num,
            message=msg,
            is_final=False,
            step_type="thought_token",
            phase=node or "",
            content=msg,
        )
    if event_type == "token":
        return AdminQueryPlaygroundStepResponse(
            step=step_num,
            message="",
            is_final=False,
            step_type="thought_token",
            phase="response_synthesizer",
            content=str(event.get("content") or ""),
        )
    if event_type == "reasoning_token":
        return AdminQueryPlaygroundStepResponse(
            step=step_num,
            message="",
            is_final=False,
            step_type="thought_token",
            phase=node or "",
            content=str(event.get("content") or ""),
        )

    # ── Clarification / interrupt ──────────────────────────────────────────
    if event_type == "clarification_request":
        return AdminQueryPlaygroundStepResponse(
            step=step_num,
            message=str(event.get("question") or "Clarification needed"),
            is_final=False,
            step_type="status",
            phase="clarification",
            status="awaiting_input",
            detail=str(event.get("source", "")),
            payload={"options": event.get("options") or []} if event.get("options") else None,
        )
    if event_type == "interrupt_request":
        payload = event.get("payload") or event
        return AdminQueryPlaygroundStepResponse(
            step=step_num,
            message=str(event.get("question") or "Interrupted — clarification needed"),
            is_final=False,
            step_type="status",
            phase="clarification",
            status="interrupted",
            detail=str(event.get("source", "")),
            payload=payload if isinstance(payload, dict) else None,
        )

    # ── Error ──────────────────────────────────────────────────────────────
    if event_type == "error":
        return AdminQueryPlaygroundStepResponse(
            step=step_num,
            message=str(event.get("message") or "An error occurred"),
            is_final=True,
            step_type="final_answer",
            phase="error",
            status="error",
            content=str(event.get("message") or ""),
        )

    # ── Final answer ────────────────────────────────────────────────────────
    if event_type == "final_answer":
        payload = event.get("payload")
        if isinstance(payload, dict):
            return AdminQueryPlaygroundStepResponse(
                step=step_num,
                message=str(event.get("message") or payload.get("response", "")),
                is_final=bool(event.get("is_final", True)),
                step_type="final_answer",
                phase="complete",
                status="done",
                content=str(payload.get("response", "")),
                response_type=str(payload.get("response_type", "answer")),
                payload=payload,
                pipeline_summary=event.get("pipeline_summary") if isinstance(event.get("pipeline_summary"), dict) else None,
            )
        return AdminQueryPlaygroundStepResponse(
            step=step_num,
            message=str(event.get("message") or ""),
            is_final=bool(event.get("is_final", True)),
            step_type="final_answer",
            phase="complete",
            status="done",
        )

    # ── Fallback ───────────────────────────────────────────────────────────
    msg = event.get("message") or event_type or "Processing..."
    return AdminQueryPlaygroundStepResponse(
        step=step_num,
        message=str(msg),
        is_final=False,
        step_type="status",
    )


@dataclass
class _PlaygroundStreamCapture:
    """Side-channel values observed while relaying SSE frames to the playground."""

    grounded_tables: List[str] = field(default_factory=list)


def _playground_shape_sse_chunk(
    sse_chunk: Any,
    *,
    db_session_id: int,
    capture: _PlaygroundStreamCapture,
) -> str:
    """Reshape a raw SSE chunk for the playground without dropping events.

    Every ``data:`` line in the chunk is parsed and re-emitted, so multi-event
    chunks (a graph that flushes more than one frame per write) survive intact.
    """
    if isinstance(sse_chunk, (bytes, bytearray)):
        sse_chunk = sse_chunk.decode("utf-8", errors="ignore")
    chunk_text = str(sse_chunk)

    out_lines: List[str] = []
    for line in chunk_text.split("\n"):
        stripped = line.strip()
        if not stripped.startswith("data: "):
            if stripped:
                out_lines.append(line)
            continue
        try:
            evt = json.loads(stripped[6:])
        except json.JSONDecodeError:
            out_lines.append(line)
            continue
        if not isinstance(evt, dict):
            out_lines.append(line)
            continue

        etype = evt.get("type", "")

        if etype == "node_complete" and evt.get("node") == "grounding":
            capture.grounded_tables = list(evt.get("grounded_tables") or [])

        elif etype == "final_answer":
            payload = evt.get("payload")
            if isinstance(payload, dict):
                payload["session_id"] = db_session_id
                payload["content"] = payload.get("response")
                payload["data"] = payload.get("query_result", [])
                evt["payload"] = payload

        elif etype == "interrupt_request":
            evt["session_id"] = db_session_id
            payload = evt.get("payload")
            if isinstance(payload, dict):
                payload["session_id"] = db_session_id
                evt["payload"] = payload
            else:
                evt["payload"] = {"session_id": db_session_id}

        elif etype == "error":
            err_msg = str(evt.get("message", "An error occurred"))
            evt = {
                "type": "final_answer",
                "step_type": "final_answer",
                "is_final": True,
                "payload": {
                    "response_type": "error",
                    "content": err_msg,
                    "sql_query": None,
                    "data": [],
                    "session_id": db_session_id,
                },
            }

        out_lines.append(f"data: {json.dumps(evt)}")

    return "\n".join(out_lines) + ("\n\n" if out_lines else "")


async def _playground_catalog_context(
    *,
    db: "AsyncSession",
    connection: "Connection",
    current_user: "User",
) -> Tuple[str, Any, Any, Dict[str, Any]]:
    """Resolve structure catalog pins (Jev Luna / governed KB) for one playground turn."""
    from simple_nlsql.catalog_resolve import (
        catalog_unavailable_message,
        resolve_catalog_context,
    )
    from routers.assist_sql_utils import resolve_assist_company_code

    company_code = resolve_assist_company_code(current_user, connection)
    catalog_readiness, catalog_snapshot, catalog_pins = await resolve_catalog_context(
        db,
        company_code=company_code,
        connection_id=int(connection.id),
        effective_tables=[],
        blocked_message=catalog_unavailable_message(connection.type),
    )
    return company_code, catalog_readiness, catalog_snapshot, catalog_pins


def _playground_catalog_eligible(
    *,
    db_type: str,
    catalog_snapshot: Any,
    catalog_pins: Dict[str, Any],
    connection_obj: Any,
    sql_only: bool,
    run_sql: Optional[str],
) -> bool:
    """SQL MetaKB catalog-direct only (Mongo uses ``resolve_mongo_turn_route``)."""
    if sql_only or (run_sql or "").strip():
        return False
    if connection_obj is None:
        return False

    from simple_nlsql.chat_routing import is_mongo_db_type
    from simple_nlsql.sql.routing import should_route_sql_catalog_direct

    if is_mongo_db_type(db_type):
        return False

    return should_route_sql_catalog_direct(
        db_type=db_type,
        catalog_pins=catalog_pins,
        catalog_snapshot=catalog_snapshot,
    )


def _playground_graph_config(
    *,
    thread_id: str,
    db: "AsyncSession",
    connection: "Connection",
    current_user: "User",
    catalog_readiness: Any,
    catalog_snapshot: Any,
) -> Dict[str, Any]:
    """Graph config matching main chat.

    ``connection`` and ``catalog_snapshot`` are what make
    ``should_try_catalog_graph_fallback`` reachable, so a governed-graph failure
    can hand off to catalog-direct instead of dying on the schema explorer.
    """
    return {
        "configurable": {
            "thread_id": thread_id,
            "db": db,
            "connection": connection,
            "user": current_user,
            "is_admin": current_user.is_admin(),
            "catalog_readiness": catalog_readiness,
            "catalog_snapshot": catalog_snapshot,
        },
    }


async def _persist_playground_grounding(
    db_session_id: Optional[int],
    capture: _PlaygroundStreamCapture,
    query: str,
) -> None:
    """Persist grounded tables for follow-up queries (never fail the turn)."""
    if not capture.grounded_tables or not db_session_id:
        return
    try:
        await _set_playground_context(
            db_session_id,
            {
                "grounded_tables": list(capture.grounded_tables),
                "query_summary": query[:200],
            },
        )
    except Exception as exc:
        _log.warning("playground: _set_playground_context failed: %s", exc)


async def _iter_playground_catalog_events(
    *,
    query: str,
    connection: "Connection",
    current_user: "User",
    request: "Request",
    db: "AsyncSession",
    db_session_id: int,
    thread_id: str,
    chat_history: Optional[List[Dict[str, Any]]],
    catalog_snapshot: Any,
    catalog_pins: Dict[str, Any],
    capture: _PlaygroundStreamCapture,
) -> AsyncGenerator[str, None]:
    """Yield catalog-direct SSE frames shaped for the playground."""
    from nlsql.router import _sse_heartbeat_seconds, _stream_with_heartbeat
    from simple_nlsql.stream_session import iter_catalog_routing_sse_events

    source = iter_catalog_routing_sse_events(
        query=query,
        db_type=str(getattr(connection, "type", "") or "mysql"),
        conn_id_int=int(connection.id),
        catalog_snapshot=catalog_snapshot,
        catalog_pins=catalog_pins,
        chat_history=chat_history,
        db_session_id=db_session_id,
        user_name=str(getattr(current_user, "name", "") or ""),
        user_tz=getattr(request.state, "user_tz", "UTC"),
        user_localtime=getattr(request.state, "user_localtime", ""),
        effective_tables=[],
    )
    async for event in _stream_with_heartbeat(
        source,
        heartbeat_seconds=_sse_heartbeat_seconds(),
        stream_id=thread_id,
    ):
        yield _playground_shape_sse_chunk(
            event, db_session_id=db_session_id, capture=capture
        )


async def _iter_playground_mongo_events(
    *,
    query: str,
    connection: "Connection",
    current_user: "User",
    request: "Request",
    db: "AsyncSession",
    db_session_id: int,
    thread_id: str,
    chat_history: Optional[List[Dict[str, Any]]],
    catalog_snapshot: Any,
    catalog_pins: Dict[str, Any],
    company_code: str,
    mongo_turn_route: str,
    capture: _PlaygroundStreamCapture,
) -> AsyncGenerator[str, None]:
    """Mongo KB or Jev-Luna path — same routing as main chat ``/new-nl-sql/stream``."""
    from nlsql.router import _sse_heartbeat_seconds, _stream_with_heartbeat
    from simple_nlsql.mongo.stream import (
        stream_mongo_chat_events,
        stream_mongo_jev_chat_events,
    )

    user_name = str(getattr(current_user, "name", "") or "")
    user_tz = getattr(request.state, "user_tz", "UTC")
    user_localtime = getattr(request.state, "user_localtime", "")

    async def _source() -> AsyncGenerator[str, None]:
        if mongo_turn_route == "mongo_jev":
            async for event in stream_mongo_jev_chat_events(
                query=query,
                connection=connection,
                chat_history=chat_history,
                db_session_id=db_session_id,
                db=db,
                company_code=company_code,
                user_tz=user_tz,
                user_localtime=user_localtime,
                user_name=user_name,
            ):
                yield event
        else:
            async for event in stream_mongo_chat_events(
                query=query,
                connection=connection,
                catalog_snapshot=catalog_snapshot,
                catalog_pins=catalog_pins,
                chat_history=chat_history,
                db_session_id=db_session_id,
                db=db,
                user_tz=user_tz,
                user_localtime=user_localtime,
                user_name=user_name,
            ):
                yield event

    async for event in _stream_with_heartbeat(
        _source(),
        heartbeat_seconds=_sse_heartbeat_seconds(),
        stream_id=thread_id,
    ):
        yield _playground_shape_sse_chunk(
            event, db_session_id=db_session_id, capture=capture
        )


async def _run_pranay_playground_stream(
    *,
    connection: "Connection",
    current_user: "User",
    db: "AsyncSession",
    req_body: "PlaygroundQueryRequest",
    request: "Request",
    sql_only: bool = False,
    run_sql: Optional[str] = None,
    connection_id: Optional[int] = None,
    user_id: Optional[int] = None,
):
    """Stream the playground NL turn on a session that outlives the request.

    The playground resolves ``Connection``/``User`` from the request-scoped
    ``get_db`` session and then hands them to a ``StreamingResponse`` body, which
    only starts running *after* that dependency has rolled back and closed its
    session. Every column on those ORM instances is expired by then, so
    ``ensure_connection_pool_and_langchain_db`` sees ``id=None``/``type=None`` and
    the turn dies with "Connection details are unavailable".

    ``catalog_direct_db_session`` already solves this for the catalog-direct path
    by opening its own session for the life of the stream; the graph path had no
    such safety net. So when the caller captures the ids while the request
    session is still alive, we re-bind ``connection``, ``current_user`` and ``db``
    to a stream-lived session and run the turn against that.
    """
    if connection_id is None or user_id is None:
        # No ids captured — fall back to the caller's (possibly expired) objects.
        async for chunk in _pranay_stream_body(
            connection=connection,
            current_user=current_user,
            db=db,
            req_body=req_body,
            request=request,
            sql_only=sql_only,
            run_sql=run_sql,
        ):
            yield chunk
        return

    from simple_nlsql.stream_session import catalog_direct_db_session

    async with catalog_direct_db_session(int(connection_id)) as (stream_db, stream_conn):
        stream_user = await stream_db.get(User, int(user_id))
        if stream_user is None:
            raise HTTPException(status_code=401, detail="User session is no longer available")
        async for chunk in _pranay_stream_body(
            connection=stream_conn,
            current_user=stream_user,
            db=stream_db,
            req_body=req_body,
            request=request,
            sql_only=sql_only,
            run_sql=run_sql,
        ):
            yield chunk


async def _pranay_stream_body(
    *,
    connection: "Connection",
    current_user: "User",
    db: "AsyncSession",
    req_body: "PlaygroundQueryRequest",
    request: "Request",
    sql_only: bool = False,
    run_sql: Optional[str] = None,
):
    """Yield SSE strings from the nlsql LangGraph pipeline for the playground.

    sql_only=True: preview mode — generate SQL, skip execution.
    run_sql=set:   run mode — validate and execute user-supplied SQL.
    Neither set:   test mode — full pipeline (NL → SQL → execute).
    """
    resume_answer = getattr(req_body, "resume_answer", None)

    # Ensure checkpointer is ready (RedisSaver connects lazily)
    from nlsql.checkpointer import ensure_checkpointer_setup
    await ensure_checkpointer_setup()

    # Connection pool setup
    langchain_db, err = await ensure_connection_pool_and_langchain_db(connection)
    if err:
        raise HTTPException(status_code=503, detail=err)

    if langchain_db is not None:
        try:
            register_langchain_db(connection.id, langchain_db)
        except Exception as _e:
            _log.warning("playground: register_langchain_db failed (conn=%s): %s", connection.id, _e)

    # Resolve session — needed for both fresh and resume flows
    db_session_id = await _get_or_create_playground_session(
        db=db,
        session_id=req_body.session_id,
        user_id=current_user.id,
        connection_id=connection.id,
    )

    thread_id = f"playground:{current_user.id}:{connection.id}:{db_session_id}"

    # Routing state, initialised here so the resume path (which skips the
    # fresh-query block below) still has a valid catalog/graph configuration.
    db_type = str(getattr(connection, "type", "") or "mysql")
    capture = _PlaygroundStreamCapture()
    catalog_readiness: Any = None
    catalog_snapshot: Any = None
    catalog_pins: Dict[str, Any] = {}
    company_code = str(getattr(current_user, "company_id", "") or "")
    use_full_nlsql_graph = False
    mongo_turn_route: Optional[str] = None

    # The Mongo planner never raises a LangGraph interrupt, so a resume flag on
    # a document engine can only be stale. Command(resume=...) against a graph
    # that never checkpointed answers nothing and falls through to the SQL
    # graph, which then emits MySQL for a MongoDB connection. Treat it as fresh.
    if resume_answer and db_type.strip().lower() in {"mongodb", "mongo"}:
        _log.warning(
            "playground: ignoring resume_answer on non-SQL engine connection=%s type=%s",
            connection.id,
            db_type,
        )
        resume_answer = None
        req_body = copy.copy(req_body)
        req_body.resume_answer = None

    if resume_answer:
        # ── Resume flow — same pattern as main chat ──────────────────────
        graph_input = Command(resume=resume_answer)
    else:
        # ── Fresh query flow ─────────────────────────────────────────────
        (chat_history, _), session_digest = await asyncio.gather(
            load_context(session_id_int=db_session_id, db=db),
            session_memory_service.get_digest(
                user_id=current_user.id,
                connection_id=connection.id,
                session_id=str(db_session_id),
                db=db,
            ),
        )

        # Persist user query before the graph runs
        await persist_user_turn(
            session_id_int=db_session_id,
            query=req_body.message.strip(),
            connection_id=connection.id,
            db=db,
        )

        user_name = str(getattr(current_user, "name", "") or "")
        user_tz = getattr(request.state, "user_tz", "UTC")
        user_localtime = getattr(request.state, "user_localtime", "")

        # ── Routing parity with main chat (nlsql/router.py → stream_query) ─────
        # 1. Resolve the MetaKB catalog (also feeds graph config + graph_input).
        #    Always resolved, including graph-only paths (sql_only / run_sql):
        #    main chat resolves it unconditionally, and the graph needs the MetaKB
        #    pins so the fallback can restore the catalog after main-path
        #    grounding fails (e.g. embeddings unavailable). Without them the
        #    fallback reports the catalog as unavailable.
        # 2. Governed KB fully ready (readiness gate + embedding probe) → full graph.
        # 3. Otherwise, when catalog-direct is eligible → catalog-direct.
        # 4. Mongo (incl. sql_only preview) uses mongo_kb / mongo_jev — never SQL graph.
        # 5. run_sql keeps graph/run path; SQL sql_only uses graph with sql_only=True.
        if connection is not None:
            try:
                (
                    company_code,
                    catalog_readiness,
                    catalog_snapshot,
                    catalog_pins,
                ) = await _playground_catalog_context(
                    db=db, connection=connection, current_user=current_user,
                )
            except Exception as exc:  # never fail the turn on catalog resolution
                _log.warning("[playground] catalog resolve failed: %s", exc)
                company_code = str(getattr(current_user, "company_id", "") or "")

        if not (run_sql or "").strip():
            from simple_nlsql.chat_routing import (
                is_mongo_db_type,
                resolve_mongo_turn_route,
                should_use_full_nlsql_graph,
            )

            if company_code and int(connection.id) > 0:
                if is_mongo_db_type(db_type):
                    mongo_turn_route, _route_meta = await resolve_mongo_turn_route(
                        db,
                        company_code=company_code,
                        connection_id=int(connection.id),
                        query=req_body.message.strip(),
                        db_type=db_type,
                    )
                elif not sql_only:
                    use_full_nlsql_graph, _route_meta = await should_use_full_nlsql_graph(
                        db,
                        company_code=company_code,
                        connection_id=int(connection.id),
                        query=req_body.message.strip(),
                        db_type=db_type,
                    )

            if mongo_turn_route in {"mongo_kb", "mongo_jev"}:
                _log.info(
                    "[playground] mongo turn route=%s connection=%s",
                    mongo_turn_route,
                    connection.id,
                )
                async for event in _iter_playground_mongo_events(
                    query=req_body.message.strip(),
                    connection=connection,
                    current_user=current_user,
                    request=request,
                    db=db,
                    db_session_id=db_session_id,
                    thread_id=thread_id,
                    chat_history=chat_history,
                    catalog_snapshot=catalog_snapshot,
                    catalog_pins=catalog_pins,
                    company_code=company_code,
                    mongo_turn_route=mongo_turn_route,
                    capture=capture,
                ):
                    yield event
                await _persist_playground_grounding(
                    db_session_id, capture, req_body.message
                )
                return

            if is_mongo_db_type(db_type) and mongo_turn_route not in {"mongo_kb", "mongo_jev"}:
                raise HTTPException(
                    status_code=503,
                    detail="Mongo playground could not resolve mongo_kb or mongo_jev routing.",
                )

            if not use_full_nlsql_graph and _playground_catalog_eligible(
                db_type=db_type,
                catalog_snapshot=catalog_snapshot,
                catalog_pins=catalog_pins,
                connection_obj=connection,
                sql_only=sql_only,
                run_sql=run_sql,
            ):
                _log.info(
                    "[playground] catalog-direct connection=%s engine=%s catalog=%s",
                    connection.id, db_type,
                    str((catalog_pins or {}).get("catalog_source") or "-"),
                )
                async for event in _iter_playground_catalog_events(
                    query=req_body.message.strip(),
                    connection=connection,
                    current_user=current_user,
                    request=request,
                    db=db,
                    db_session_id=db_session_id,
                    thread_id=thread_id,
                    chat_history=chat_history,
                    catalog_snapshot=catalog_snapshot,
                    catalog_pins=catalog_pins,
                    capture=capture,
                ):
                    yield event
                await _persist_playground_grounding(
                    db_session_id, capture, req_body.message
                )
                return
            _log.info(
                "[playground] full graph connection=%s engine=%s ready=%s",
                connection.id, db_type, use_full_nlsql_graph,
            )

        graph_input = {
            "query": req_body.message.strip(),
            "connection_id": str(connection.id),
            "connection_error": None,
            "company_code": str(current_user.company_id or ""),
            "user_id": str(current_user.id),
            "user_name": user_name,
            "user_localtime": user_localtime,
            "user_tz": user_tz,
            "db_session_id": db_session_id,
            "chat_history": chat_history or [],
            "session_digest": session_digest,
            "sql_only": sql_only,
            "run_sql": run_sql,
            "response_style": "normal",
            "user_tone": "direct",
            "greeting_context": "neutral",
            "intent_classification": {},
            "follow_up_type": "new",
            "meta_route": "",
            "session_goal": "",
            "intent_needs_refresh": False,
            "intent_refresh_complete": False,
            "structured_intent": {},
            "grounded_tables": [],
            "available_tables": [],
            "hints": {},
            "early_sql": None,
            "feedback_decision": None,
            "feedback_examples": [],
            "feedback_rules": [],
            "join_conditions": [],
            "column_context": {},
            "grounding_conflict": {},
            "stale_hint": {},
            "transformed_queries": {},
            "plan_approved": None,
            "planner_context": None,
            "planner_clarification_count": 0,
            "planner_clarification_notes": [],
            "planner_pending_clarification": {},
            "planner_pending_preview": {},
            "planner_asked_questions": [],
            "planner_reviewed_plan_fingerprint": None,
            "investigation_plan": {},
            "execution_checklist": [],
            "intermediate_tables": [],
            "join_planning_failed": False,
            "schema_agent_result": {},
            "kb_agent_result": {},
            "feedback_agent_result": [],
            "merge_conflicts": [],
            "assembled_context": None,
            "context_gaps": [],
            "context_conflicts": [],
            "context_decision": None,
            "gap_fill_instructions": "",
            "replan_count": 0,
            "phase4_pending_clarification": {},
            "generated_sql": "",
            "sql_explanation": "",
            "sql_retry_count": 0,
            "validation_passed": False,
            "validation_errors": [],
            "join_guardrail_blocked": False,
            "reflection_count": 0,
            "reflection_feedback": [],
            "reflection_decision": None,
            "query_result": [],
            "execution_error": None,
            "rows_count": 0,
            "response_type": "answer",
            "chart_spec": None,
            "final_response": "",
            "response_mode": "conversational",
            "prior_sql": "",
            "modification_type": "cosmetic",
            "extracted_rule": "",
            "learning_type": "",
            # Fallback / explorer reset defaults + MetaKB pins. The pins are what
            # let should_try_catalog_graph_fallback find the catalog and hand a
            # failed governed run off to catalog-direct.
            **fresh_query_fallback_defaults(
                effective_tables=[],
                available_tables=[],
                db_type=db_type,
                sql_dialect=db_type if db_type in {"mysql", "postgresql", "postgres"} else "mysql",
            ),
            **catalog_pins,
        }

    config = _playground_graph_config(
        thread_id=thread_id,
        db=db,
        connection=connection,
        current_user=current_user,
        catalog_readiness=catalog_readiness,
        catalog_snapshot=catalog_snapshot,
    )

    graph_error: Optional[BaseException] = None

    try:
        async for sse_chunk in stream_graph_events(
            graph=get_graph(),
            graph_input=graph_input,
            config=config,
            user_id=current_user.id,
            connection_id=connection.id,
            db_session_id=db_session_id,
            db=db,
        ):
            yield _playground_shape_sse_chunk(
                sse_chunk, db_session_id=db_session_id, capture=capture,
            )
    except HTTPException:
        raise
    except Exception as _stream_err:
        # A Maven cutoff is a policy block, not a graph failure — never route
        # around it on another engine.
        restricted_event = _maven_restricted_sse_or_none(_stream_err)
        if restricted_event is not None:
            yield restricted_event
            return
        graph_error = _stream_err

    # ── Graph failed → catalog-direct (raised errors only) ──────────────────
    if graph_error is not None and use_full_nlsql_graph and not (run_sql or "").strip():
        _log.warning(
            "playground: graph failed, retrying on catalog-direct (conn=%s): %s",
            connection.id, graph_error,
        )
        delivered = False
        try:
            async for event in _iter_playground_catalog_events(
                query=str(getattr(req_body, "message", "") or "").strip(),
                connection=connection,
                current_user=current_user,
                request=request,
                db=db,
                db_session_id=db_session_id,
                thread_id=thread_id,
                chat_history=None,
                catalog_snapshot=catalog_snapshot,
                catalog_pins=catalog_pins,
                capture=capture,
            ):
                delivered = True
                yield event
        except Exception as fallback_err:
            _log.warning(
                "playground: catalog-direct fallback failed (conn=%s): %s",
                connection.id, fallback_err,
            )
        if delivered:
            graph_error = None

    if graph_error is not None:
        _log.error(
            "playground stream error (conn=%s user=%s): %s",
            connection.id, current_user.id, graph_error, exc_info=graph_error,
        )
        _err_payload = {
            "type": "final_answer",
            "step_type": "final_answer",
            "is_final": True,
            "payload": {
                "response_type": "error",
                "content": f"An error occurred while processing your query: {graph_error}",
            },
        }
        yield f"data: {json.dumps(_err_payload)}\n\n"

    # Persist grounded-tables context for follow-up queries
    await _persist_playground_grounding(db_session_id, capture, req_body.message)


@router.get(
    "/admin/query-playground/connections",
    response_model=List[AdminPlaygroundConnectionResponse],
)
async def list_admin_playground_connections(
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    owned_only: bool = Query(
        True,
        description="If true, return only connections owned by the current user (admins still see the company pool).",
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    scoped_company_code = _resolve_admin_scope_company_code(
        current_user=current_user,
        company_code=company_code,
    )
    # Admins always see the company connection pool (mirrors GET /connections).
    effective_owned_only = owned_only and not current_user.is_admin()
    accessible_connections = await _list_accessible_connections(
        db=db,
        current_user=current_user,
        owned_only=effective_owned_only,
    )
    if scoped_company_code is not None:
        accessible_connections = [
            connection
            for connection in accessible_connections
            if (connection.company_code or "") == scoped_company_code
        ]

    if not accessible_connections:
        return []

    connection_ids = [int(connection.id) for connection in accessible_connections]
    owner = aliased(User)

    connections_result = await db.execute(
        select(Connection, owner.name, owner.email)
        .outerjoin(owner, owner.id == Connection.user_id)
        .where(
            Connection.id.in_(connection_ids),
            Connection.is_deleted == 0,
        )
        .order_by(Connection.connection_name.asc(), Connection.id.asc())
    )
    connection_rows = list(connections_result.all())

    count_stmt = (
        select(
            AdminQueryTrainingExample.connection_id,
            func.count(AdminQueryTrainingExample.id),
        )
        .where(AdminQueryTrainingExample.is_active == 1)
        .group_by(AdminQueryTrainingExample.connection_id)
    )
    if scoped_company_code is not None:
        count_stmt = count_stmt.where(AdminQueryTrainingExample.company_id == scoped_company_code)
    count_result = await db.execute(count_stmt)
    training_counts = {
        int(connection_id): int(count or 0)
        for connection_id, count in count_result.all()
    }

    from document_intelligence import ingest as doc_ingest

    await doc_ingest.attach_document_ingest_fields(
        db, [connection for connection, _owner_name, _owner_email in connection_rows]
    )
    return [
        _build_admin_connection_response(
            connection=connection,
            owner_name=owner_name,
            owner_email=owner_email,
            approved_training_count=training_counts.get(int(connection.id), 0),
        )
        for connection, owner_name, owner_email in connection_rows
    ]


@router.get(
    "/admin/query-playground/connections/{connection_id:int}",
    response_model=AdminPlaygroundConnectionResponse,
)
async def get_admin_playground_connection(
    connection_id: int,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    owned_only: bool = Query(
        True,
        description="If true, allow access only to connections owned by the current user.",
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    scoped_company_code = _resolve_admin_scope_company_code(
        current_user=current_user,
        company_code=company_code,
    )
    connection, owner_name, owner_email, _ = await _fetch_scoped_connection_row(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
        company_code=company_code,
        owned_only=owned_only,
    )
    count_stmt = select(func.count(AdminQueryTrainingExample.id)).where(
        AdminQueryTrainingExample.connection_id == connection_id,
        AdminQueryTrainingExample.is_active == 1,
    )
    if scoped_company_code is not None:
        count_stmt = count_stmt.where(AdminQueryTrainingExample.company_id == scoped_company_code)
    count_result = await db.execute(count_stmt)
    approved_training_count = int(count_result.scalar() or 0)
    from document_intelligence import ingest as doc_ingest

    await doc_ingest.attach_document_ingest_fields(db, [connection])
    return _build_admin_connection_response(
        connection=connection,
        owner_name=owner_name,
        owner_email=owner_email,
        approved_training_count=approved_training_count,
    )


@router.put(
    "/admin/query-playground/connections/{connection_id:int}",
    response_model=AdminPlaygroundConnectionResponse,
)
async def update_admin_playground_connection(
    connection_id: int,
    request: Request,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    owned_only: bool = Query(
        True,
        description="If true, allow updates only to connections owned by the current user.",
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    scoped_company_code = _resolve_admin_scope_company_code(
        current_user=current_user,
        company_code=company_code,
    )
    connection_input, schema_file, proxy_user = await _parse_connection_request(
        request,
        current_user=current_user,
    )
    db_connection, owner_name, owner_email, _ = await _fetch_scoped_connection_row(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
        company_code=company_code,
        owned_only=owned_only,
    )

    if connection_input.connectionName != db_connection.connection_name:
        conflict_result = await db.execute(
            select(Connection).where(
                Connection.connection_name == connection_input.connectionName,
                Connection.user_id == db_connection.user_id,
                Connection.id != connection_id,
                Connection.is_deleted == 0,
            )
        )
        if conflict_result.scalar_one_or_none():
            raise HTTPException(
                status_code=400,
                detail="A connection with this name already exists for that owner.",
            )

    if proxy_user or is_remote_query_proxy_connection(db_connection):
        await _update_proxy_connection(
            db_connection=db_connection,
            connection=connection_input,
            schema_file=schema_file,
            db=db,
            current_user=current_user,
        )
    else:
        db_connection.type = connection_input.type
        db_connection.connection_name = connection_input.connectionName
        db_connection.host = connection_input.host
        db_connection.port = int(connection_input.port)
        db_connection.database = connection_input.database
        if str(db_connection.type or "").lower() == "document":
            db_connection.host = str(db_connection.host or "")[:255]
            db_connection.database = str(db_connection.database or "")[:255]
        db_connection.username = connection_input.username
        if connection_input.role_permissions is not None:
            db_connection.set_role_permissions(connection_input.role_permissions)
        if connection_input.password:
            db_connection.encrypted_password = encrypt_password(connection_input.password)
        await db.commit()
        await db.refresh(db_connection)

    count_stmt = select(func.count(AdminQueryTrainingExample.id)).where(
        AdminQueryTrainingExample.connection_id == connection_id,
        AdminQueryTrainingExample.is_active == 1,
    )
    if scoped_company_code is not None:
        count_stmt = count_stmt.where(AdminQueryTrainingExample.company_id == scoped_company_code)
    count_result = await db.execute(count_stmt)
    from document_intelligence import ingest as doc_ingest

    await doc_ingest.attach_document_ingest_fields(db, [db_connection])
    return _build_admin_connection_response(
        connection=db_connection,
        owner_name=owner_name,
        owner_email=owner_email,
        approved_training_count=int(count_result.scalar() or 0),
    )


@router.get(
    "/admin/query-playground/connections/{connection_id:int}/table-context",
    response_model=ConnectionTableContextResponse,
)
async def get_admin_playground_table_context(
    connection_id: int,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    owned_only: bool = Query(
        True,
        description="If true, allow access only to connections owned by the current user.",
    ),
    force_refresh: bool = Query(False, description="Force live metadata extraction instead of using cached data."),
    search: Optional[str] = Query(None, description="Case-insensitive substring search on table_name."),
    page: Optional[int] = Query(None, ge=1, description="1-based page number for paginated infinite scroll."),
    page_size: int = Query(20, ge=1, le=200, description="Number of rows to return per page when page is provided."),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    connection = await _resolve_playground_connection(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
        company_code=company_code,
        owned_only=owned_only,
    )
    _raise_if_document_sql_unsupported(connection)

    if force_refresh:
        refresh_result = await refresh_connection_table_metadata_from_source(
            db,
            user=current_user,
            connection=connection,
        )
        metadata_bundle = {
            "tables": refresh_result["tables"],
            "metadata_status": refresh_result["metadata_status"],
            "cache_status": refresh_result["cache_status"],
        }
        recommendations = refresh_result["recommendations"]
        recommendation_status = refresh_result["recommendation_status"]
    else:
        metadata_bundle = await ensure_connection_table_metadata(
            db,
            user=current_user,
            connection=connection,
            force_refresh=False,
        )
        recommendations = await get_connection_table_preferences(
            db,
            user_id=current_user.id,
            connection_id=connection.id,
        )
        recommendation_status = "ready"
        if not recommendations:
            recommendations, _ = await refresh_connection_table_preferences(
                db,
                user=current_user,
                connection=connection,
            )
            recommendation_status = "generated"

    filtered_tables = _filter_by_table_name(metadata_bundle["tables"], search)
    filtered_recommendations = _filter_by_table_name(recommendations, search)
    pinned_recommendations, paged_tables, total_table_count, recommended_count, has_more = _split_table_context_payload(
        tables=filtered_tables,
        recommendations=filtered_recommendations,
        page=page,
        page_size=page_size,
    )

    return _build_connection_table_context_response(
        connection_id=connection.id,
        user_id=current_user.id,
        recommendation_status=recommendation_status,
        search=(str(search).strip() or None) if search is not None else None,
        page=page,
        page_size=page_size if page is not None else None,
        total_table_count=total_table_count,
        has_more=has_more,
        tables=paged_tables,
    )


@router.get(
    "/admin/query-playground/connections/{connection_id:int}/table-recommendations",
    response_model=ConnectionTableRecommendationListResponse,
)
async def get_admin_playground_table_recommendations(
    connection_id: int,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    owned_only: bool = Query(
        True,
        description="If true, allow access only to connections owned by the current user.",
    ),
    search: Optional[str] = Query(None, description="Case-insensitive substring search on table_name."),
    page: Optional[int] = Query(None, ge=1, description="1-based page number for paginated infinite scroll."),
    page_size: int = Query(20, ge=1, le=200, description="Number of rows to return per page when page is provided."),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    connection = await _resolve_playground_connection(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
        company_code=company_code,
        owned_only=owned_only,
    )
    _raise_if_document_sql_unsupported(connection)

    recommendations = await get_connection_table_preferences(
        db,
        user_id=current_user.id,
        connection_id=connection.id,
    )
    recommendation_status = "ready"
    if not recommendations:
        recommendations, _ = await refresh_connection_table_preferences(
            db,
            user=current_user,
            connection=connection,
        )
        recommendation_status = "generated"

    filtered_recommendations = _filter_by_table_name(recommendations, search)
    paged_recommendations, total_table_count, has_more = _paginate_items(
        filtered_recommendations,
        page=page,
        page_size=page_size,
    )

    return ConnectionTableRecommendationListResponse(
        connection_id=connection.id,
        generated_for_user_id=current_user.id,
        recommendation_status=recommendation_status,
        search=(str(search).strip() or None) if search is not None else None,
        page=page,
        page_size=page_size if page is not None else None,
        total_table_count=total_table_count,
        has_more=has_more,
        tables=paged_recommendations,
    )


@router.post(
    "/admin/query-playground/connections/{connection_id:int}/schema/refresh",
    response_model=ConnectionSchemaRefreshDispatchResponse,
    status_code=202,
)
async def refresh_admin_playground_schema(
    connection_id: int,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    owned_only: bool = Query(
        True,
        description="If true, allow access only to connections owned by the current user.",
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    connection = await _resolve_playground_connection(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
        company_code=company_code,
        owned_only=owned_only,
    )
    _raise_if_document_sql_unsupported(connection)

    dispatch = await dispatch_connection_schema_refresh(
        connection_id=connection.id,
        connection_user_id=connection.user_id,
        requested_by_user_id=current_user.id,
    )
    request_id = dispatch.get("request_id")
    if not request_id:
        raise HTTPException(status_code=403, detail=dispatch)
    return ConnectionSchemaRefreshDispatchResponse(
        request_id=request_id,
        connection_id=connection.id,
        status="queued" if dispatch.get("status") == "enqueued" else dispatch.get("status", "queued"),
        progress_percent=int(dispatch.get("progress_percent") or 0),
        message=dispatch.get("message") or "Schema refresh is queued.",
        status_url=(
            f"/admin/query-playground/connections/{connection.id}/schema/refresh/{request_id}"
        ),
    )


@router.get(
    "/admin/query-playground/connections/{connection_id:int}/schema/refresh/{request_id}",
    response_model=ConnectionSchemaRefreshStatusResponse,
)
async def get_admin_playground_schema_refresh_status(
    connection_id: int,
    request_id: str,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    owned_only: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    connection = await _resolve_playground_connection(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
        company_code=company_code,
        owned_only=owned_only,
    )
    _raise_if_document_sql_unsupported(connection)
    payload = await get_schema_refresh_job(request_id)
    if payload is None or int(payload.get("connection_id") or 0) != connection.id:
        raise HTTPException(status_code=404, detail="Schema refresh request not found.")
    return ConnectionSchemaRefreshStatusResponse(**payload)


@router.post(
    "/admin/query-playground/connections/{connection_id:int}/table-recommendations/refresh",
    response_model=ConnectionTableRecommendationListResponse,
)
async def refresh_admin_playground_table_recommendations(
    connection_id: int,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    owned_only: bool = Query(
        True,
        description="If true, allow access only to connections owned by the current user.",
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    connection = await _resolve_playground_connection(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
        company_code=company_code,
        owned_only=owned_only,
    )
    _raise_if_document_sql_unsupported(connection)

    recommendations, _ = await refresh_connection_table_preferences(
        db,
        user=current_user,
        connection=connection,
    )
    return ConnectionTableRecommendationListResponse(
        connection_id=connection.id,
        generated_for_user_id=current_user.id,
        recommendation_status="refreshed",
        total_table_count=len(recommendations),
        has_more=False,
        tables=recommendations,
    )


@router.put(
    "/admin/query-playground/connections/{connection_id:int}/table-recommendations/selection",
    response_model=ConnectionTableRecommendationListResponse,
)
async def update_admin_playground_table_selection(
    connection_id: int,
    request: ConnectionTableSelectionUpdateRequest,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    owned_only: bool = Query(
        True,
        description="If true, allow access only to connections owned by the current user.",
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    connection = await _resolve_playground_connection(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
        company_code=company_code,
        owned_only=owned_only,
    )
    _raise_if_document_sql_unsupported(connection)

    try:
        recommendations = await apply_connection_table_selection(
            db,
            user=current_user,
            connection=connection,
            selected_tables=request.selected_tables,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return ConnectionTableRecommendationListResponse(
        connection_id=connection.id,
        generated_for_user_id=current_user.id,
        recommendation_status="updated",
        total_table_count=len(recommendations),
        has_more=False,
        tables=recommendations,
    )


@router.get(
    "/admin/query-playground/connections/{connection_id:int}/saved-knowledge",
    response_model=AdminPlaygroundSavedKnowledgeResponse,
)
async def get_admin_playground_saved_knowledge(
    connection_id: int,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    owned_only: bool = Query(
        True,
        description="If true, allow access only to connections owned by the current user.",
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Return all context KB and database KB entries saved for this connection, including:
    - KB from approved training examples (test-time entries that were approved)
    - Company context prompts (general/technical) from company_configs
    - Company uploaded documents metadata (vectorized in Qdrant)
    - Current user persona prompts from user_persona_preferences
    All entries are read-only from the playground.
    """
    connection, _, _, owner_company_id = await _fetch_scoped_connection_row(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
        company_code=company_code,
        owned_only=owned_only,
    )
    effective_company_code = (
        owner_company_id
        or getattr(connection, "company_code", None)
        or getattr(current_user, "company_id", None)
    )

    # ── 1. KB from approved training examples ────────────────────────────────
    result = await db.execute(
        select(
            AdminQueryTrainingExample.id,
            AdminQueryTrainingExample.label,
            AdminQueryTrainingExample.response_payload,
        ).where(
            AdminQueryTrainingExample.connection_id == connection_id,
            AdminQueryTrainingExample.is_active == 1,
        )
    )
    rows = result.all()

    seen_context: set = set()
    seen_database: set = set()
    context_entries: List[AdminPlaygroundSavedKnowledgeEntry] = []
    database_entries: List[AdminPlaygroundSavedKnowledgeEntry] = []

    for example_id, label, raw_payload in rows:
        payload = deserialize_training_payload_snapshot(raw_payload)
        context_kb, database_kb, _, _, _ = extract_training_snapshot_context(payload)

        for text in context_kb:
            normalized = text.strip()
            if normalized and normalized not in seen_context:
                seen_context.add(normalized)
                context_entries.append(
                    AdminPlaygroundSavedKnowledgeEntry(
                        text=normalized,
                        source_example_id=example_id,
                        source_label=label,
                    )
                )

        for text in database_kb:
            normalized = text.strip()
            if normalized and normalized not in seen_database:
                seen_database.add(normalized)
                database_entries.append(
                    AdminPlaygroundSavedKnowledgeEntry(
                        text=normalized,
                        source_example_id=example_id,
                        source_label=label,
                    )
                )

    # ── 2. Company context from company_configs ───────────────────────────────
    company_context_entries: List[AdminPlaygroundSystemContextEntry] = []
    company_doc_entries: List[AdminPlaygroundDocumentEntry] = []

    if effective_company_code:
        cc_result = await db.execute(
            select(
                CompanyConfig.general_prompt,
                CompanyConfig.technical_prompt,
                CompanyConfig.prompt,
            ).where(CompanyConfig.company_code == effective_company_code)
        )
        cc_row = cc_result.first()
        if cc_row:
            general = str(cc_row.general_prompt or cc_row.prompt or "").strip()
            technical = str(cc_row.technical_prompt or "").strip()
            if general:
                company_context_entries.append(
                    AdminPlaygroundSystemContextEntry(
                        text=general,
                        source_type="company_general",
                        source_label="Company general prompt",
                    )
                )
            if technical:
                company_context_entries.append(
                    AdminPlaygroundSystemContextEntry(
                        text=technical,
                        source_type="company_technical",
                        source_label="Company technical / SQL prompt",
                    )
                )

        docs_result = await db.execute(
            select(
                CompanyConfigDocument.id,
                CompanyConfigDocument.file_name,
                CompanyConfigDocument.context_status,
                CompanyConfigDocument.context,
            ).where(CompanyConfigDocument.company_code == effective_company_code)
            .order_by(CompanyConfigDocument.created_at.asc(), CompanyConfigDocument.id.asc())
        )
        for doc in docs_result.all():
            status = str(doc.context_status or "none").lower()
            is_vectorized = status == "ready" or str(doc.context or "").strip() == "[VECTORIZED IN QDRANT]"
            company_doc_entries.append(
                AdminPlaygroundDocumentEntry(
                    file_name=str(doc.file_name or ""),
                    status=status,
                    is_vectorized=is_vectorized,
                    document_id=int(doc.id),
                )
            )

    # ── 3. User persona context ───────────────────────────────────────────────
    user_context_entries: List[AdminPlaygroundSystemContextEntry] = []
    current_user_id = _safe_user_id(current_user)

    up_result = await db.execute(
        select(
            UserPersonaPreference.general_prompt,
            UserPersonaPreference.technical_prompt,
        ).where(UserPersonaPreference.user_id == current_user_id)
    )
    up_row = up_result.first()
    if up_row:
        u_general = str(up_row.general_prompt or "").strip()
        u_technical = str(up_row.technical_prompt or "").strip()
        if u_general:
            user_context_entries.append(
                AdminPlaygroundSystemContextEntry(
                    text=u_general,
                    source_type="user_general",
                    source_label="User persona general prompt",
                )
            )
        if u_technical:
            user_context_entries.append(
                AdminPlaygroundSystemContextEntry(
                    text=u_technical,
                    source_type="user_technical",
                    source_label="User persona technical / SQL prompt",
                )
            )

    return AdminPlaygroundSavedKnowledgeResponse(
        connection_id=connection_id,
        context_kb=context_entries,
        database_kb=database_entries,
        total_context_kb_count=len(context_entries),
        total_database_kb_count=len(database_entries),
        company_context=company_context_entries,
        company_documents=company_doc_entries,
        user_context=user_context_entries,
    )


@router.post(
    "/admin/query-playground/knowledge-files/extract",
    response_model=AdminPlaygroundKnowledgeFileExtractResponse,
)
async def extract_admin_playground_knowledge_files(
    kb_type: str = Form(...),
    files: Optional[List[UploadFile]] = File(None),
    file: Optional[UploadFile] = File(None),
    current_user: User = Depends(get_current_user),
):
    if not current_user.has_playground_access():
        raise HTTPException(status_code=403, detail="Admin access required")

    normalized_kb_type = _normalize_playground_kb_type(kb_type)
    uploads: List[UploadFile] = []
    if files:
        uploads.extend(files)
    if file is not None:
        uploads.append(file)
    uploads = [upload for upload in uploads if getattr(upload, "filename", None)]

    if not uploads:
        raise HTTPException(status_code=400, detail="At least one file is required.")
    if len(uploads) > _PLAYGROUND_KB_MAX_FILES:
        raise HTTPException(
            status_code=400,
            detail=f"Upload up to {_PLAYGROUND_KB_MAX_FILES} files per request.",
        )

    extracted_files: List[AdminPlaygroundKnowledgeFileResponse] = []
    merged_entries: List[str] = []
    for upload in uploads:
        content = await upload.read()
        entries, preview = _extract_playground_kb_entries(
            filename=upload.filename or "document",
            content=content,
        )
        file_response = AdminPlaygroundKnowledgeFileResponse(
            file_name=upload.filename or "document",
            kb_type=normalized_kb_type,
            content_type=upload.content_type,
            file_size_bytes=len(content),
            entry_count=len(entries),
            entries=entries,
            text_preview=preview,
        )
        extracted_files.append(file_response)
        merged_entries.extend(entries)

    return AdminPlaygroundKnowledgeFileExtractResponse(
        kb_type=normalized_kb_type,
        entries=merged_entries,
        files=extracted_files,
    )


@router.post(
    "/admin/query-playground/connections/{connection_id:int}/query-test",
    response_model=AdminQueryPlaygroundTestResponse,
)
async def run_admin_playground_query_test(
    connection_id: int,
    req_body: PlaygroundQueryRequest,
    request: Request,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    owned_only: bool = Query(
        True,
        description="If true, allow testing only against connections owned by the current user.",
    ),
    sql_only: bool = Query(
        False,
        description="If true, generate only SQL (do not execute against the database).",
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    connection = await _resolve_playground_connection(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
        company_code=company_code,
        owned_only=owned_only,
    )
    _raise_if_document_sql_unsupported(connection)
    # Capture ids now: the stream body runs after get_db has closed its session,
    # at which point these ORM objects are expired and unreadable.
    stream_connection_id = int(connection_id)
    stream_user_id = int(current_user.id)

    step_items: List[AdminQueryPlaygroundStepResponse] = []
    final_payload: Optional[Dict[str, Any]] = None
    final_response_type: Optional[str] = None
    sql_query: Optional[str] = None
    step_counter = [0]

    async for chunk in _run_pranay_playground_stream(
        connection=connection,
        current_user=current_user,
        db=db,
        req_body=req_body,
        request=request,
        sql_only=sql_only,
        connection_id=stream_connection_id,
        user_id=stream_user_id,
    ):
        for parsed_event in _parse_agent_stream_events(chunk):
            step = _map_stream_event_to_playground_step(parsed_event, step_counter)
            if step is not None:
                step_items.append(step)
            if parsed_event.get("is_final") or parsed_event.get("type") == "final_answer":
                final_payload = parsed_event.get("payload") if isinstance(parsed_event.get("payload"), dict) else None
                final_response_type = (
                    parsed_event.get("response_type")
                    or (final_payload or {}).get("response_type")
                )
                sql_query = (final_payload or {}).get("sql_query")
    step_items = _compact_playground_steps(step_items)
    context_for_connection = await _build_connection_context_payload(
        db=db,
        user_id=_safe_user_id(current_user),
        connection_id=connection_id,
        session_id=req_body.session_id,
    )
    pipeline_summary = _extract_step_pipeline_summary(step_items)
    validation_result = validate_sql_query(sql_query or "", [])
    tables_used = list(
        pipeline_summary.get("tables_used")
        if isinstance(pipeline_summary.get("tables_used"), list)
        else _extract_tables_used_from_sql(sql_query or "")
    )
    table_descriptions = await _fetch_table_descriptions_for_connection(db, connection_id)
    preview_rows = []
    if isinstance((final_payload or {}).get("query_result"), list):
        preview_rows = list((final_payload or {}).get("query_result")[:3])
    elif isinstance((final_payload or {}).get("data"), list):
        preview_rows = list((final_payload or {}).get("data")[:3])
    query_result_list = (
        (final_payload or {}).get("query_result")
        if isinstance((final_payload or {}).get("query_result"), list)
        else (final_payload or {}).get("data")
        if isinstance((final_payload or {}).get("data"), list)
        else None
    )
    query_row_count = len(query_result_list) if query_result_list is not None else None
    result_summary = _build_playground_result_summary(
        title="Query Results",
        preview_rows=preview_rows,
        validation_result=validation_result,
        tables_used=tables_used,
        context_for_connection=context_for_connection,
        pipeline_summary=pipeline_summary,
        row_count=query_row_count,
        columns=list(preview_rows[0].keys()) if preview_rows and isinstance(preview_rows[0], dict) else None,
        table_descriptions=table_descriptions,
    )
    explanation = _build_playground_explanation(
        sql_query=sql_query or "",
        tables_used=tables_used,
        context_for_connection=context_for_connection,
        ai_summary=(final_payload or {}).get("response") if isinstance(final_payload, dict) else None,
        validation_result=validation_result,
        table_descriptions=table_descriptions,
        row_count=query_row_count,
    )

    return AdminQueryPlaygroundTestResponse(
        connection_id=connection_id,
        message=req_body.message,
        session_id=req_body.session_id,
        steps=step_items,
        final_payload=final_payload,
        final_response_type=final_response_type,
        sql_query=sql_query,
        context_for_connection=context_for_connection,
        result_summary=result_summary,
        explanation=explanation,
    )


@router.post(
    "/admin/query-playground/connections/{connection_id:int}/query-preview",
)
async def preview_admin_playground_sql(
    connection_id: int,
    req_body: PlaygroundQueryRequest,
    request: Request,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    owned_only: bool = Query(
        True,
        description="If true, allow testing only against connections owned by the current user.",
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    connection = await _resolve_playground_connection(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
        company_code=company_code,
        owned_only=owned_only,
    )
    _raise_if_document_sql_unsupported(connection)
    # Capture ids now: the stream body runs after get_db has closed its session.
    stream_connection_id = int(connection_id)
    stream_user_id = int(current_user.id)

    async def _safe_stream():
        try:
            async for chunk in _run_pranay_playground_stream(
                connection=connection,
                current_user=current_user,
                db=db,
                req_body=req_body,
                request=request,
                sql_only=True,
                connection_id=stream_connection_id,
                user_id=stream_user_id,
            ):
                yield chunk
        except HTTPException as _he:
            _err = {"type": "error", "payload": {"response_type": "error", "response": _he.detail}}
            yield f"data: {json.dumps(_err)}\n\n"
        except Exception as _e:
            restricted_event = _maven_restricted_sse_or_none(_e)
            if restricted_event is not None:
                yield restricted_event
                return
            import logging as _log
            _log.getLogger(__name__).error("preview_admin_playground_sql stream error (conn=%s): %s", connection_id, _e, exc_info=True)
            _err = {"type": "error", "payload": {"response_type": "error", "response": f"Stream error: {_e}"}}
            yield f"data: {json.dumps(_err)}\n\n"

    return StreamingResponse(
        _safe_stream(),
        media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


def _is_mongo_connection(connection: Any) -> bool:
    return str(getattr(connection, "type", "") or "").strip().lower() in {"mongodb", "mongo"}


def _parse_mongo_pipeline(raw: str) -> list[dict[str, Any]]:
    """Parse a caller-supplied MongoDB aggregation pipeline (JSON array of stages)."""
    text = (raw or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="sql_query (Mongo pipeline) is required")
    if not text.startswith("["):
        raise HTTPException(
            status_code=400,
            detail=(
                "MongoDB connections require an aggregation pipeline as a JSON array "
                "of stages, not a SQL statement."
            ),
        )
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"MongoDB pipeline is not valid JSON: {exc}",
        ) from exc
    if not isinstance(parsed, list) or not parsed:
        raise HTTPException(
            status_code=400,
            detail="MongoDB pipeline must be a non-empty JSON array of stages.",
        )
    if not all(isinstance(stage, dict) for stage in parsed):
        raise HTTPException(
            status_code=400,
            detail="Each MongoDB pipeline stage must be a JSON object.",
        )
    return parsed


async def _ensure_playground_mongo_pool(connection: Any) -> Any:
    """Return a live pymongo client for a playground connection, establishing on demand."""
    from metakb.warehouse_pool import ensure_warehouse_pool

    try:
        pool_info = await ensure_warehouse_pool(connection)
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=(
                "MongoDB connection is not active. "
                f"Reconnect the data source and retry. ({exc})"
            ),
        ) from exc
    pool = pool_info.get("pool") if isinstance(pool_info, dict) else pool_info
    if not pool:
        raise HTTPException(
            status_code=503,
            detail="MongoDB connection is not active. Reconnect the data source and retry.",
        )
    return pool


def _mongo_pipeline_field_paths(pipeline: list) -> set[str]:
    """Collect top-level document fields a pipeline reads.

    Used only to log a hint when the collection cannot be resolved.
    """
    fields: set[str] = set()

    def _add(key: Any) -> None:
        name = str(key or "").strip()
        if name and not name.startswith("$") and "." not in name:
            fields.add(name)

    def _walk(value: Any) -> None:
        if isinstance(value, dict):
            for key, sub in value.items():
                _add(key)
                _walk(sub)
        elif isinstance(value, list):
            for item in value:
                _walk(item)

    for stage in pipeline:
        if isinstance(stage, dict):
            for name, spec in stage.items():
                if name == "$match":
                    _walk(spec)
    return fields


async def _run_mongo_playground_pipeline(
    *,
    connection: Any,
    db: AsyncSession,
    pipeline_json: str,
    requested_collection: Optional[str],
) -> Tuple[str, str, List[str], List[Dict[str, Any]]]:
    """Execute a caller-supplied Mongo pipeline exactly as chat/dashboard/report do.

    Returns ``(pipeline_json, collection, columns, rows)``. The nlsql graph executer
    is SQL-only and the Mongo catalog-direct stream refuses caller SQL, so playground
    run mode resolves the collection then delegates to the shared
    ``execute_mongo_pipeline`` routine.
    """
    from simple_nlsql.mongo.catalog_context import catalog_collection_names
    from simple_nlsql.mongo.executor import execute_mongo_pipeline
    from simple_nlsql.mongo.guardrails import MongoGuardrailError
    from simple_nlsql.mongo.stream import recall_mongo_collection

    parsed = _parse_mongo_pipeline(pipeline_json)
    conn_id = int(getattr(connection, "id", 0) or 0)

    allowed: set[str] = set()
    try:
        from simple_nlsql.catalog_resolve import resolve_catalog_context

        _readiness, snapshot, _pins = await resolve_catalog_context(
            db,
            company_code=str(getattr(connection, "company_code", "") or ""),
            connection_id=conn_id,
            effective_tables=[],
        )
        allowed = catalog_collection_names(snapshot)
    except Exception:
        allowed = set()

    collection = (requested_collection or "").strip()
    if not collection and len(allowed) == 1:
        collection = next(iter(allowed))
    if not collection:
        # A pipeline carries no collection name, so reuse the one the planner
        # resolved for this connection on the last generated Mongo turn.
        recalled = await recall_mongo_collection(conn_id)
        if recalled and (not allowed or recalled in allowed):
            collection = recalled
    if not collection:
        raise HTTPException(
            status_code=400,
            detail=(
                "mongo_collection could not be resolved. A Mongo aggregation "
                "pipeline does not carry a collection name. Generate the pipeline "
                "in this playground first, or pass mongo_collection explicitly. "
                f"Catalog exposes {len(allowed)} collection(s): "
                f"{', '.join(sorted(allowed)[:20]) or 'none'}."
            ),
        )

    pool_info = await _ensure_playground_mongo_pool(connection)
    timeout_ms = int(getattr(connection, "statement_timeout_ms", None) or 30_000)
    try:
        collection, pipeline, columns, rows = await execute_mongo_pipeline(
            pool_info,
            database_name=str(getattr(connection, "database", "") or ""),
            collection_name=collection,
            pipeline=parsed,
            allowed_collections=allowed or None,
            max_time_ms=timeout_ms,
        )
    except MongoGuardrailError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"MongoDB pipeline rejected: {exc.user_message}",
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=422,
            detail=f"MongoDB execution failed: {exc}",
        ) from exc

    return (
        json.dumps(pipeline, default=str),
        collection,
        list(columns or []),
        list(rows or []),
    )


@router.post(
    "/admin/query-playground/connections/{connection_id:int}/run",
    response_model=AdminQueryPlaygroundRunResponse,
)
async def run_admin_playground_sql(
    connection_id: int,
    req_body: AdminQueryPlaygroundRunRequest,
    request: Request,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    owned_only: bool = Query(
        True,
        description="If true, allow run only against connections owned by the current user.",
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    connection = await _resolve_playground_connection(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
        company_code=company_code,
        owned_only=owned_only,
    )
    _raise_if_document_sql_unsupported(connection)
    # Capture ids now: the stream body runs after get_db has closed its session.
    stream_connection_id = int(connection_id)
    stream_user_id = int(current_user.id)
    sql_query = (req_body.sql_query or "").strip()
    if not sql_query:
        raise HTTPException(status_code=400, detail="sql_query is required")

    # MongoDB connections take an aggregation pipeline, not SQL. validate_sql_query
    # is a sqlglot parser and would reject any pipeline with "not a SELECT".
    if _is_mongo_connection(connection):
        pipeline_json, collection, mongo_columns, mongo_rows = (
            await _run_mongo_playground_pipeline(
                connection=connection,
                db=db,
                pipeline_json=sql_query,
                requested_collection=req_body.mongo_collection,
            )
        )
        # run_aggregation already returns JSON-safe rows (ObjectId->str,
        # datetime->isoformat, Decimal->float). Do NOT pass them through
        # convert_decimals_for_json: its final `hasattr(obj, "__str__")`
        # fallback stringifies every scalar, turning int counts into "41839".
        cleaned_mongo_rows = [dict(row) for row in mongo_rows]
        mongo_context = await _build_connection_context_payload(
            db=db,
            user_id=_safe_user_id(current_user),
            connection_id=connection_id,
        )
        mongo_validation: Dict[str, Any] = {
            "valid": True,
            "error": None,
            "suggestion": None,
        }
        mongo_tables_used = [collection]
        mongo_pipeline_summary = {
            "engine": "mongodb",
            "mongo_collection": collection,
            "tables_used": mongo_tables_used,
            "syntax_valid": True,
            "rows_count": len(cleaned_mongo_rows),
        }
        return AdminQueryPlaygroundRunResponse(
            connection_id=connection_id,
            sql_query=pipeline_json,
            ai_steps=list(req_body.ai_steps or []),
            columns=mongo_columns,
            row_count=len(cleaned_mongo_rows),
            data=cleaned_mongo_rows,
            context_for_connection=mongo_context,
            result_summary=_build_playground_result_summary(
                title="Query Results",
                preview_rows=cleaned_mongo_rows[:3],
                validation_result=mongo_validation,
                tables_used=mongo_tables_used,
                context_for_connection=mongo_context,
                pipeline_summary=mongo_pipeline_summary,
                row_count=len(cleaned_mongo_rows),
                columns=mongo_columns,
                table_descriptions={},
            ),
            explanation=_build_playground_explanation(
                sql_query=pipeline_json,
                tables_used=mongo_tables_used,
                context_for_connection=mongo_context,
                validation_result=mongo_validation,
                row_count=len(cleaned_mongo_rows),
            ),
        )

    validation_result = validate_sql_query(sql_query, [])
    if not validation_result.get("valid"):
        raise HTTPException(
            status_code=400,
            detail=f"{validation_result.get('error')}. {validation_result.get('suggestion')}",
        )

    # Build a lightweight nested request so we can reuse the pranay stream pipeline
    inner_req = PlaygroundQueryRequest(
        message=req_body.question or "Execute SQL analysis",
        session_id=None,
        selected_tables=None,
    )

    final_payload: Optional[dict] = None
    clarification: Optional[dict] = None

    async for chunk in _run_pranay_playground_stream(
        connection=connection,
        current_user=current_user,
        db=db,
        req_body=inner_req,
        request=request,
        run_sql=sql_query,
        connection_id=stream_connection_id,
        user_id=stream_user_id,
    ):
        for parsed_event in _parse_agent_stream_events(chunk):
            if parsed_event.get("type") == "final_answer":
                p = parsed_event.get("payload")
                if isinstance(p, dict):
                    final_payload = p
            elif parsed_event.get("type") == "interrupt_request":
                # The planner/supervisor can pause for a clarification. That is a
                # legitimate outcome, not a missing result — surface it instead of
                # raising "Graph did not produce a result".
                clarification = parsed_event
            elif parsed_event.get("type") == "error":
                raise HTTPException(
                    status_code=422,
                    detail=parsed_event.get("message", "SQL execution failed"),
                )

    if final_payload is None and clarification is not None:
        context_for_connection = await _build_connection_context_payload(
            db=db,
            user_id=_safe_user_id(current_user),
            connection_id=connection_id,
        )
        return AdminQueryPlaygroundRunResponse(
            connection_id=connection_id,
            sql_query=sql_query,
            ai_steps=list(req_body.ai_steps or []),
            context_for_connection=context_for_connection,
            status="clarification_required",
            clarification_question=clarification.get("question") or "",
            interrupt_type=clarification.get("interrupt_type") or "clarification",
            clarification_source=clarification.get("source") or "",
            session_id=clarification.get("session_id"),
        )

    if final_payload is None:
        raise HTTPException(status_code=500, detail="Graph did not produce a result")

    if final_payload.get("response_type") == "error":
        raise HTTPException(
            status_code=422,
            detail=final_payload.get("content", "SQL execution failed"),
        )

    query_result = final_payload.get("query_result") or []
    generated_sql = final_payload.get("sql_query") or sql_query
    rows_count = final_payload.get("rows_count", len(query_result))

    cleaned_rows = convert_decimals_for_json(query_result)
    columns = list(cleaned_rows[0].keys()) if cleaned_rows else []
    context_for_connection = await _build_connection_context_payload(
        db=db,
        user_id=_safe_user_id(current_user),
        connection_id=connection_id,
    )
    tables_used = list(_extract_tables_used_from_sql(generated_sql))
    try:
        table_descriptions = await _fetch_table_descriptions_for_connection(db, connection_id)
    except Exception:
        table_descriptions = {}
    result_summary = _build_playground_result_summary(
        title="Query Results",
        preview_rows=cleaned_rows[:3],
        validation_result=validation_result,
        tables_used=tables_used,
        context_for_connection=context_for_connection,
        pipeline_summary={},
        row_count=rows_count,
        columns=columns,
        table_descriptions=table_descriptions,
    )
    explanation = _build_playground_explanation(
        sql_query=generated_sql,
        tables_used=tables_used,
        context_for_connection=context_for_connection,
        ai_summary=None,
        validation_result=validation_result,
        table_descriptions=table_descriptions,
        row_count=rows_count,
    )
    return AdminQueryPlaygroundRunResponse(
        connection_id=connection_id,
        sql_query=generated_sql,
        ai_steps=list(req_body.ai_steps or []),
        columns=columns,
        row_count=rows_count,
        data=cleaned_rows,
        context_for_connection=context_for_connection,
        result_summary=result_summary,
        explanation=explanation,
    )


@router.post(
    "/admin/query-playground/connections/{connection_id:int}/query-test/stream",
)
async def stream_admin_playground_query_test(
    connection_id: int,
    req_body: PlaygroundQueryRequest,
    request: Request,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    owned_only: bool = Query(
        True,
        description="If true, allow testing only against connections owned by the current user.",
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    connection = await _resolve_playground_connection(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
        company_code=company_code,
        owned_only=owned_only,
    )
    _raise_if_document_sql_unsupported(connection)
    # Capture ids now: the stream body runs after get_db has closed its session.
    stream_connection_id = int(connection_id)
    stream_user_id = int(current_user.id)

    async def _safe_stream():
        try:
            async for chunk in _run_pranay_playground_stream(
                connection=connection,
                current_user=current_user,
                db=db,
                req_body=req_body,
                request=request,
                connection_id=stream_connection_id,
                user_id=stream_user_id,
            ):
                yield chunk
        except HTTPException as _he:
            _err = {"type": "final_answer", "is_final": True, "step_type": "final_answer", "payload": {"response_type": "error", "content": _he.detail}}
            yield f"data: {json.dumps(_err)}\n\n"
        except Exception as _e:
            restricted_event = _maven_restricted_sse_or_none(_e)
            if restricted_event is not None:
                yield restricted_event
                return
            import logging as _log
            _log.getLogger(__name__).error("stream_admin_playground_query_test error (conn=%s): %s", connection_id, _e, exc_info=True)
            _err = {"type": "final_answer", "is_final": True, "step_type": "final_answer", "payload": {"response_type": "error", "content": f"Stream error: {_e}"}}
            yield f"data: {json.dumps(_err)}\n\n"

    return StreamingResponse(
        _safe_stream(),
        media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


class _KBChatRequest(BaseModel):
    message: str
    session_id: Optional[int] = None
    agent: Optional[str] = None


class _PlaygroundIntentRequest(BaseModel):
    message: str


class _PlaygroundIntentResponse(BaseModel):
    intent: str    # "SQL" | "KB_CHAT"
    confidence: float


_INTENT_FEW_SHOT_PROMPT = """\
You are routing a user message to one of three backend endpoints. Choose the correct one.

## SQL endpoint
Executes natural language → SQL → returns data rows, counts, aggregates, charts.
Use when: user wants to query, analyze, or explore actual stored data.

## KB_CHAT endpoint
Manages configuration and knowledge base: select/deselect tables, create/view/edit KB records
(metrics, KPIs, joins, business rules, constraints, workflows, column profiles, query patterns).
Use when: user wants to configure tables, manage KB records, understand system/schema/workflow
structure, or give an instruction about how the system should behave for a class of queries.

## UNSURE
Use this when: The message is genuinely ambiguous — it could plausibly trigger EITHER a SQL data query OR a KB configuration action and you cannot confidently pick one. This happens when the phrasing mixes data retrieval intent with configuration intent, or is too vague to distinguish between them.

## Core decision test
→ User wants DATA ROWS from the database (actual stored numbers, names, amounts, dates) = SQL
→ User wants to understand/configure HOW THE SYSTEM WORKS (schema, rules, workflows, constraints) = KB_CHAT
→ User gives an INSTRUCTION about how queries should behave = KB_CHAT

If you cannot confidently distinguish between the two → UNSURE

## SQL — data queries
"how many orders last month" -> SQL
"total revenue this quarter" -> SQL
"top 10 customers by sales" -> SQL
"compare orders across regions" -> SQL
"list all failed transactions" -> SQL
"average order value by category" -> SQL
"sales trend over the past 6 months" -> SQL
"which customers haven't ordered in 90 days" -> SQL
"what happened to orders in Q3" -> SQL
"give me a breakdown by product category" -> SQL

## KB_CHAT — table selection
"use only orders and customers tables" -> KB_CHAT
"remove products table from selection" -> KB_CHAT
"select all tables" -> KB_CHAT
"deselect everything" -> KB_CHAT
"what tables are currently selected" -> KB_CHAT
"which tables do I have available" -> KB_CHAT

## KB_CHAT — knowledge base records
"add total_revenue as a metric" -> KB_CHAT
"define a KPI for churn rate" -> KB_CHAT
"create a join between orders and customers on order_id" -> KB_CHAT
"add a business rule: status must be active" -> KB_CHAT
"show me the knowledge base" -> KB_CHAT
"what metrics are defined" -> KB_CHAT
"list the KB records for the orders table" -> KB_CHAT

## KB_CHAT — schema metadata edits
"update the description for the orders table" -> KB_CHAT
"edit the description of customer_id column" -> KB_CHAT
"set the table comment for the products table" -> KB_CHAT
"update column datatype for status" -> KB_CHAT

## KB_CHAT — greetings, identity, off-topic
"hi" -> KB_CHAT
"hello" -> KB_CHAT
"who are you" -> KB_CHAT
"what can you do" -> KB_CHAT
"who built you" -> KB_CHAT
"thanks" -> KB_CHAT
"what time is it" -> KB_CHAT

## UNSURE examples (ambiguous — could be data query or KB config)
"show me orders" -> UNSURE
"what are my metrics" -> UNSURE
"tell me about revenue" -> UNSURE
"give me the customers data" -> UNSURE
"what do you know about products" -> UNSURE
"show me everything" -> UNSURE
"what's in the database" -> UNSURE

## CRITICAL — look-alike traps: phrasing looks like SQL but intent is KB_CHAT
These all use SQL-like surface words (what/how many/list/show/when) but the user is asking
about system structure, schema, or workflow rules — NOT requesting data rows from the database.

Schema questions — asking what the schema contains, not querying stored values:
"what data is in the customers table" -> KB_CHAT       [schema structure, not SELECT *]
"what values can status take" -> KB_CHAT               [constraint definition, not SELECT DISTINCT]
"what are the possible values for order_type" -> KB_CHAT
"what columns does the orders table have" -> KB_CHAT

Workflow / state-machine questions — asking how the process works, not filtering data by date:
"when does an order move to fulfilled" -> KB_CHAT      [workflow transition rule, not a date filter]
"what triggers an insert into the audit log" -> KB_CHAT
"how does an order become completed" -> KB_CHAT
"what are the stages in the approval process" -> KB_CHAT

Process-quantity questions — asking about process/system structure, not COUNT on data rows:
"how many days does an order stay in pending" -> KB_CHAT   [SLA rule, not a COUNT query]
"how many stages are there in the onboarding flow" -> KB_CHAT

KB-record list questions — asking for KB records, not database rows:
"list all conditions that apply to invoices" -> KB_CHAT    [KB constraint records, not SELECT rows]
"show the workflow steps for order processing" -> KB_CHAT  [KB workflow record, not SELECT steps]
"what are the business rules for revenue" -> KB_CHAT
"what join conditions exist between orders and shipments" -> KB_CHAT

## KB_CHAT — instructional / business-rule pattern → always KB_CHAT
User tells the system HOW TO RESPOND to a class of queries, not asking for data.
Key signals: "if the user asks", "whenever", "when asked", "always return/use/show",
"never show", "treat X as Y", "use X for Y", "represent X as Y", "default to", "must give/return/use".

"if the user asks about sales, use the transactions table" -> KB_CHAT
"whenever user asks about staff, treat it as the employees table" -> KB_CHAT
"when asked about clients, always join with the contacts table" -> KB_CHAT
"always use invoices for billing questions" -> KB_CHAT
"never show cancelled records in results" -> KB_CHAT
"for revenue questions default to current month if no date given" -> KB_CHAT
"if no date specified, default to this quarter" -> KB_CHAT
"represent headcount as active employees only" -> KB_CHAT
"for order queries always join with the shipments table" -> KB_CHAT

## SQL — follow-up drill-downs (continuing an active data query)
"show more" -> SQL
"next page" -> SQL
"drill down" -> SQL
"break it down further" -> SQL
"also include" -> SQL
"now show the details" -> SQL
"group by that" -> SQL
"sort by revenue" -> SQL
"what about last year" -> SQL
"and their teams" -> SQL

## SQL — single entity reference (user naming a table/entity to query)
"invoices" -> SQL
"contracts" -> SQL
"transactions" -> SQL
"shipments" -> SQL
"employees" -> SQL
"vendors" -> SQL
"payments" -> SQL
"orders" -> SQL
"leads" -> SQL

## Key distinctions
"list all [filtered rows]" → SQL      vs    "list all conditions/rules/stages" → KB_CHAT
"show top N [records]" → SQL          vs    "show the workflow steps" → KB_CHAT
"how many [record count]" → SQL       vs    "how many days/stages in a process" → KB_CHAT
"when [date filter on rows]" → SQL    vs    "when does [entity] move to [status]" → KB_CHAT
"show more / drill down / next page" → SQL   vs    "tell me more / explain that" → KB_CHAT
Any instructional "if user asks X / always Y / never Z" → KB_CHAT (business rule, always)

Message: "{message}"
Respond with JSON only: {{"intent": "SQL" | "KB_CHAT" | "UNSURE", "confidence": 0.0}}"""



_SQL_FOLLOWUP_EXACT = {
    "show more", "load more", "next page", "show next", "expand this",
    "break it down further", "break it down", "drill down", "drill down further",
    "more results", "show all", "next", "previous", "prev page",
}

_SQL_FOLLOWUP_STARTSWITH = (
    "show more", "load more", "and also", "also show", "also include",
    "now show", "now group", "now sort", "now filter", "and the total",
    "and their", "what about the", "sort by", "order by", "group by",
    "filter by", "just the", "only the", "top ", "bottom ", "limit to",
)

async def _classify_playground_intent(message: str) -> tuple[str, float]:
    import json as _json
    import re as _re
    from nlsql.agent_core.router import _TIME_DATE_PHRASES

    lower = message.lower().strip()

    # Time queries → KB_CHAT (kb-chat time pre-filter handles them)
    if any(phrase in lower for phrase in _TIME_DATE_PHRASES):
        return ("KB_CHAT", 0.95)

    # Instructional / business-rule pattern → KB_CHAT (no LLM needed)
    _INSTRUCTION_PREFIXES = (
        "if the user", "when the user", "whenever the user",
        "whenever ", "when asked", "when user asks",
        "always return", "always use", "always show", "always give",
        "never show", "never return", "never use",
        "for answering questions about", "for questions about",
        "represent ", "treat ", "use only ",
    )
    _INSTRUCTION_CONTAINS = (
        "must give", "must return", "must use", "must show",
        "you must give", "you must return", "you must use",
        "default to", "default to giving", "default to current month",
    )
    if any(lower.startswith(p) for p in _INSTRUCTION_PREFIXES):
        return ("KB_CHAT", 0.97)
    if any(p in lower for p in _INSTRUCTION_CONTAINS):
        return ("KB_CHAT", 0.97)

    # Fast-path: known SQL follow-up / drill-down patterns — skip LLM
    if lower in _SQL_FOLLOWUP_EXACT:
        return ("SQL", 0.92)
    if any(lower.startswith(p) for p in _SQL_FOLLOWUP_STARTSWITH):
        return ("SQL", 0.88)

    # LLM classifies all messages via few-shot examples
    from services.llm_provider import get_llm_lite
    from langchain_core.messages import HumanMessage

    prompt = _INTENT_FEW_SHOT_PROMPT.format(message=message.replace('"', "'"))
    try:
        response = await get_llm_lite().ainvoke([HumanMessage(content=prompt)])
        raw = (response.content or "").strip()
        json_match = _re.search(r"\{.*?\}", raw, _re.DOTALL)
        if json_match:
            parsed = _json.loads(json_match.group(0))
            intent = str(parsed.get("intent", "SQL")).strip().upper()
            if intent not in ("SQL", "KB_CHAT", "UNSURE"):
                intent = "SQL"
            confidence = min(1.0, max(0.0, float(parsed.get("confidence", 0.8))))
            # Low-confidence picks from the LLM → surface as UNSURE so the user can clarify
            if intent in ("SQL", "KB_CHAT") and confidence < 0.70:
                intent = "UNSURE"
            return (intent, confidence)
    except Exception:
        pass
    return ("SQL", 0.5)


_HITL_AGENT_SCHEMAS = {
    "agent1":  "tablename(str*), primarykey(list), pk_source(str), foreignkeys(list), tabletype(str: transactional|dimensional|reference|log_event|bridge), hasstatuscolumn(bool), hastimecolumns(bool), business_purpose(str), embedding_text(str), confidence(float)",
    "agent2":  "table(str*), column(str*), datatype(str), role(str: identifier|metric|temporal|regular), aggregation(str: SUM|AVG|COUNT|MIN|MAX|NONE), nullable(bool), nullhandling(str: STRICT|COALESCE|IGNORE), embedding_text(str), confidence(float)",
    "agent3":  "left_table(str*), left_column(str*), right_table(str*), right_column(str*), jointype(str: INNER|LEFT|RIGHT|FULL), joinsql(str), origin(str), edgetype(str: FK|INFERRED|SEMANTIC), nullable(bool), embedding_text(str), confidence(float)",
    "agent4":  "table(str*), column(str*), operator(str), values(list), sql_fragment(str), description(str), bound(bool), is_mandatory_filter(bool), primary_entity(str), requires_join_table(bool), requires_join_condition(str), embedding_text(str), confidence(float)",
    "agent5":  "metric_name(str*), description(str), table(str*), column(str*), aggregation(str: SUM|AVG|COUNT|MIN|MAX), formula(str), null_handling(str: STRICT|COALESCE|IGNORE), bound(bool), conflict_flag(bool), embedding_text(str), confidence(float)",
    "agent6":  "logic_id(str), description(str*), sql_case_when(str), affected_columns(list), output_column(str), unresolved_references(list), has_unresolved(bool), embedding_text(str), confidence(float)",
    "agent7":  "rule_id(str), rule_type(str), description(str*), sql_hint(str), affected_tables(list), affected_columns(list), unknown_tables(list), unknown_columns(list), has_schema_binding(bool), embedding_text(str), confidence(float)",
    "agent8":  "role_name(str*), description(str), table(str), column(str), match_type(str), bound(bool), embedding_text(str), confidence(float)",
    "agent9":  "flow_name(str*), description(str), stages(list), stage_count(int), terminal_states(list), primary_table(str), primary_table_bound(bool), status_column(str), has_schema_binding(bool), bound_stage_count(int), embedding_text(str), confidence(float)",
    "agent10": "kpi_name(str*), description(str), formula(str), table_context(str), dependencies(list), unresolved_dependencies(list), unresolved_columns(list), has_unresolved(bool), embedding_text(str), confidence(float)",
}

_HITL_AGENT_PURPOSE = """
## HITL Agent Routing (choose correct agent for "hitl_create" action)
| User intent | Agent |
|---|---|
| Table/entity definitions, primary keys, table types | agent1 |
| Column profiles, data types, aggregation roles | agent2 |
| JOIN relationships between tables | agent3 |
| Constraints, mandatory filters, value restrictions | agent4 |
| Metrics, aggregations, calculated measures | agent5 |
| Computed/derived columns, CASE WHEN expressions | agent6 |
| Business rules, policies, domain conditions | agent7 |
| Role-based access, user permission mappings | agent8 |
| Workflows, process stages, status flows | agent9 |
| KPIs, performance indicators | agent10 |
"""


@router.post(
    "/admin/query-playground/connections/{connection_id:int}/kb-chat",
)
async def playground_kb_chat(
    connection_id: int,
    req_body: _KBChatRequest,
    request: Request,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    owned_only: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Chat with HITL KB in the context of a specific connection's selected tables.

    Supports:
    - Natural language table selection/deselection ("use only orders and customers")
    - HITL KB record creation ("add a metric: total_revenue = SUM(amount) from orders")
    - KB inspection and Q&A
    LLM routes to the correct HITL agent and actually writes the record to Qdrant.
    """
    _user_localtime = getattr(request.state, "user_localtime", "")
    _user_tz = getattr(request.state, "user_tz", "UTC")
    _user_offset = int(getattr(request.state, "user_offset_minutes", 0) or 0)

    import json as _json
    import re
    from langchain_core.messages import SystemMessage, HumanMessage, AIMessage

    # Early-exit: time queries need no LLM/DB — works even without API key configured
    from nlsql.agent_core.router import _TIME_DATE_PHRASES, human_time_string
    if any(phrase in req_body.message.lower().strip() for phrase in _TIME_DATE_PHRASES):
        from datetime import datetime as _dt, timezone as _tzc
        _now_str = human_time_string(
            user_localtime_str=_user_localtime or _dt.now(_tzc.utc).isoformat(),
            user_tz=_user_tz,
            offset_minutes=_user_offset,
        )

        async def _time_only_stream():
            yield f"data: {_json.dumps({'type': 'token', 'content': _now_str})}\n\n"
            yield f"data: {_json.dumps({'type': 'complete', 'reply': _now_str, 'result': {'action': 'none'}, 'selected_tables': None, 'noted_rule': None, 'session_id': req_body.session_id})}\n\n"

        return StreamingResponse(
            _time_only_stream(),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache", "Connection": "keep-alive"},
        )

    from routers.hitl import AGENT_MODELS
    from services.llm_provider import get_llm_lite as _get_llm_lite
    from services.table_recommendation_service import get_connection_table_preferences

    connection, _, _, _ = await _fetch_scoped_connection_row(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
        company_code=company_code,
        owned_only=owned_only,
    )

    preferences = await get_connection_table_preferences(
        db, user_id=current_user.id, connection_id=connection_id
    )
    all_tables = sorted({
        str(p.get("table_name")).strip()
        for p in preferences
        if str(p.get("table_name") or "").strip()
    })
    session_tables = await _get_session_table_selection(req_body.session_id)
    if session_tables is not None:
        selected_tables = sorted(t for t in session_tables if t in set(all_tables))
    else:
        selected_tables = sorted({
            str(p.get("table_name")).strip()
            for p in preferences
            if p.get("is_selected") and str(p.get("table_name") or "").strip()
        })
    unselected_tables = [t for t in all_tables if t not in selected_tables]

    try:
        llm = _get_llm_lite()
    except RuntimeError as _llm_err:
        raise HTTPException(status_code=503, detail=str(_llm_err))

    kb_data: Dict[str, Any] = {}
    total_records = 0
    _eff_cc = (company_code or getattr(current_user, "company_id", "") or "").strip()
    from services.vector_db import scroll_hitl_by_agent as _scroll_hitl
    for agent_name in AGENT_MODELS:
        _result = _scroll_hitl(_eff_cc, agent_name, page=1, page_size=3) if _eff_cc else {"total": 0, "items": []}
        count = _result["total"]
        total_records += count
        kb_data[agent_name] = {
            "count": count,
            "schema": _HITL_AGENT_SCHEMAS.get(agent_name, ""),
            "samples": _result["items"][:3],
        }

    connection_name = getattr(connection, "connection_name", str(connection_id))

    # Build existing joins summary for ALL tables (not just selected) so the LLM can see join_ids for delete/update
    from routers.connections import _parse_joins as _pg_parse_joins
    _joins_lines: List[str] = []
    try:
        _all_prefs_res = await db.execute(
            select(ConnectionTablePreference).where(
                ConnectionTablePreference.connection_id == connection_id,
            )
        )
        _all_prefs = _all_prefs_res.scalars().all()
        for _jp_pref in _all_prefs:
            for _j in _pg_parse_joins(_jp_pref):
                if _j.get("left_table") == _jp_pref.table_name:  # outgoing only — avoids duplicates
                    _joins_lines.append(
                        f"  join_id={_j.get('join_id', '?')} | "
                        f"{_j.get('left_table')}.{_j.get('left_column')} → "
                        f"{_j.get('right_table')}.{_j.get('right_column')} "
                        f"[{_j.get('join_type','INNER')} / {_j.get('edge_type','FK')}]"
                    )
    except Exception:
        pass
    _joins_state = "\n".join(_joins_lines) if _joins_lines else "  (none)"

    table_state_block = (
        f"\n## Table Selection State (Connection: {connection_name})\n"
        f"All available tables ({len(all_tables)}): {', '.join(all_tables) or 'none'}\n"
        f"Currently SELECTED ({len(selected_tables)}): {', '.join(selected_tables) or 'none'}\n"
        f"Currently UNSELECTED ({len(unselected_tables)}): {', '.join(unselected_tables) or 'none'}\n"
        f"\n## Existing Joins (outgoing, for selected tables)\n{_joins_state}\n"
    )

    agent_schema_block = "\n".join(
        f"  {name}: {schema}"
        for name, schema in _HITL_AGENT_SCHEMAS.items()
    )

    system_prompt = f"""You are AI assistant in the Training Playground for a database connection named "{connection_name}".
{table_state_block}
## Current HITL KB State
Total records across all agents: {total_records}

{_json.dumps(kb_data, indent=2)}

{_HITL_AGENT_PURPOSE}

## Capabilities
1. ANSWER — answer schema questions, explain KB records, give recommendations
2. SELECT_TABLES — select/deselect/add/remove tables for the connection
3. RULE_NOTE — note a business rule, policy, or instruction stated by the user. AUTO-TRIGGER: any declarative rule, business policy, "remember this", "save this", "note this", "add to memory" request MUST use this — never answer with action:none when the user is stating something to remember
4. UPDATE_TABLE_PREF — update table_desc or table_comment for a specific table
5. UPDATE_COLUMN_PREF — update description or datatype for a specific column inside a table
6. MANAGE_JOIN — add, update, or delete a join between two tables. Use join_ids from the "Existing Joins" section above for update/delete operations.

## MANAGE_JOIN Rules — CRITICAL
- When the user asks to delete or update a join by table/column names, look up the join_id from the "Existing Joins" section above and act IMMEDIATELY in one turn — never ask the user for the join_id
- If you can see a matching join in the Existing Joins list, use its join_id directly in the action JSON
- Only ask for clarification if there are MULTIPLE joins between the same two tables and you cannot determine which one the user means
- For delete: always include both left_table and right_table in the action so the fallback resolver can match by right_table if needed
- NEVER say "I need the join_id" — you already have it from the Existing Joins list above

## Table Selection Rules
- "use only X, Y" → tables = [X, Y]
- "add X to selection" → tables = currently_selected + [X]
- "remove X" / "deselect X" → tables = currently_selected minus [X]
- "select all" → tables = all_available_tables list
- "clear selection" / "deselect all" → tables = []
- Always return the COMPLETE new selection list (not a diff)
- Only use names from the available tables list — do not invent table names

## Reply Tone for Table Selection Changes
When action = select_tables, your reply text MUST:
- Name the exact tables added or removed (infer from the diff between old and new selection)
- For DESELECTION: say which table(s) were removed, give 1-2 examples of questions the user can NO LONGER ask, then give 1-2 examples of what the user CAN STILL ask using the remaining selected tables
- For SELECTION: say which table(s) were added, then give 2-3 concrete examples of questions the user CAN NOW ask with the new tables included
- Keep it concise — 3-4 sentences max
- Do NOT list all selected tables — focus only on what changed and what it enables/disables/still-enables
- Example deselect: "jobs table removed from your selection. You won't be able to ask about open positions or hiring pipeline. You can still ask about orders, customers, and revenue using your remaining tables."
- Example select: "proposals and proposal_items tables added. You can now ask things like total open proposals, proposal approval rate by client, or average proposal value."

## RULE_NOTE Triggers — ALWAYS use rule_note (never action:none) when:
- User says: "save this", "remember this", "add this to memory", "note this", "store this", "keep this"
- User states a declarative rule: "always use X for Y", "X means Y", "when asking about X use table Y", "for [topic] always query [table]", "X is defined as Y"
- User asks you to "note", "log", or "record" something for future queries
- User states a business policy, definition, or constraint about their data
- In ALL such cases: extract the rule clearly and concisely into rule_text

## RULE_NOTE Rules
- Extract rule_text as a clean, concise statement of the rule (1-2 sentences max)
- Do NOT store to any agent — just note it
- Reply warmly: "Thanks! The rule has been noted: [rule]. You can review and save it to memory using the panel on the right."

## Response Format (REQUIRED — always follow this order)

**STEP 1 — Write your reply in plain text first.** Always write at least 1-2 sentences before the JSON block. Never start with or only output the JSON block.

**STEP 2 — End with exactly one ```json block.**

Table selection change:
```json
{{"action": "select_tables", "tables": ["table_a", "table_b"]}}
```

Note a rule (user states a business rule / policy to remember):
```json
{{"action": "rule_note", "rule_text": "When users ask about proposals or opportunities for any N days, always interpret it as a month."}}
```

Informational (no change):
```json
{{"action": "none"}}
```

Update table description or comment:
```json
{{"action": "update_table_pref", "table_name": "orders", "table_desc": "new description here", "table_comment": "optional comment"}}
```
- Include only the fields the user wants to change (table_desc and/or table_comment)
- table_name must exactly match a name from the available tables list

Update a column's description or datatype:
```json
{{"action": "update_column_pref", "table_name": "orders", "column_name": "status", "description": "new column description", "datatype": "VARCHAR(50)"}}
```
- Include only the fields the user wants to change (description and/or datatype)
- column_name must be provided exactly as the user specifies

Add a join between two tables:
```json
{{"action": "manage_join", "operation": "add", "left_table": "orders", "left_column": "customer_id", "right_table": "customers", "right_column": "id", "join_type": "INNER", "edge_type": "FK", "join_desc": "Links orders to their customer"}}
```
- left_table and right_table must be names from the available tables list
- join_type: INNER | LEFT | RIGHT (default INNER)
- edge_type: FK | INFERRED | SEMANTIC (default FK)
- join_desc is optional

Update an existing join (use join_id from the Existing Joins section above):
```json
{{"action": "manage_join", "operation": "update", "left_table": "orders", "join_id": "<join_id>", "join_type": "LEFT", "edge_type": "INFERRED", "join_desc": "Updated description"}}
```
- Only include the fields the user wants to change
- join_id must come from the Existing Joins list above — never invent one

Delete an existing join (use join_id from the Existing Joins section above):
```json
{{"action": "manage_join", "operation": "delete", "left_table": "orders", "join_id": "<join_id>", "right_table": "customers"}}
```
- join_id MUST come from the Existing Joins list above — look it up yourself, never ask the user
- Always include right_table so the fallback resolver can match if needed

## MANAGE_JOIN One-Turn Examples (ALWAYS resolve and act immediately)

User: "delete the join between purchase_orders and terms"
→ Look up Existing Joins, find: join_id=1fad6138... | purchase_orders.terms_fk → terms.term_id
→ Reply: "Deleting the purchase_orders → terms join now."
→ Action:
```json
{{"action": "manage_join", "operation": "delete", "left_table": "purchase_orders", "join_id": "1fad61389e6af1f2eb5cbd5b6bfb2ac3", "right_table": "terms"}}
```

User: "change the join between orders and customers to a LEFT join"
→ Look up Existing Joins, find: join_id=a3b2c1d4... | orders.customer_id → customers.id
→ Reply: "Updating the orders → customers join to LEFT."
→ Action:
```json
{{"action": "manage_join", "operation": "update", "left_table": "orders", "join_id": "a3b2c1d4...", "join_type": "LEFT", "right_table": "customers"}}
```"""

    # kb-chat never creates sessions — read history from caller-supplied session_id only (read-only)
    prior_history: List[Dict[str, str]] = []
    if req_body.session_id:
        try:
            prior_history = await get_summarized_history(
                session_id=req_body.session_id,
                session_type="chat",
                db=db,
            )
        except Exception:
            pass

    messages = [SystemMessage(content=system_prompt)]
    for msg in prior_history:
        role = msg.get("role")
        content = msg.get("content", "")
        if role == "user":
            messages.append(HumanMessage(content=content))
        else:
            messages.append(AIMessage(content=content))
    messages.append(HumanMessage(content=req_body.message))

    async def _stream():
        # Resolve or create playground session (is_playground=1 hides it from dashboard)
        _db_session_id = req_body.session_id
        try:
            if not _db_session_id:
                _new_sess = ChatSession(
                    user_id=current_user.id,
                    connection_id=connection_id,
                    session_name="Playground KB Chat",
                    is_playground=1,
                )
                db.add(_new_sess)
                await db.flush()
                _db_session_id = _new_sess.id
            db.add(ChatMessage(
                session_id=_db_session_id,
                message_type="user",
                content=req_body.message,
                connection_id=connection_id,
            ))
            await db.commit()
        except Exception as _pe:
            import logging as _plog
            _plog.getLogger(__name__).warning("kb-chat session/message persist failed: %s", _pe)
            _db_session_id = req_body.session_id

        # ── Stage 1: Time pre-filter (reuse nlsql.agent_core phrases + formatter) ──
        from nlsql.agent_core.router import _classify_greeting
        from datetime import datetime as _dt, timezone as _tz
        _lower_msg = req_body.message.lower().strip()
        if any(phrase in _lower_msg for phrase in _TIME_DATE_PHRASES):
            _now = _dt.now(_tz.utc)
            _time_reply = human_time_string(
                user_localtime_str=_user_localtime or _now.isoformat(),
                user_tz=_user_tz,
                offset_minutes=_user_offset,
            )
            try:
                db.add(ChatMessage(session_id=_db_session_id, message_type="assistant", content=_time_reply, connection_id=connection_id))
                await db.commit()
            except Exception:
                pass
            yield f"data: {_json.dumps({'type': 'token', 'content': _time_reply})}\n\n"
            yield f"data: {_json.dumps({'type': 'complete', 'reply': _time_reply, 'result': {'action': 'none'}, 'selected_tables': None, 'noted_rule': None, 'session_id': _db_session_id})}\n\n"
            return

        # ── Stage 2: Greeting / conversational classifier ─────────────────────
        _conv_context = "\n".join(
            f"{m.get('role', '')}: {m.get('content', '')}" for m in prior_history[-6:]
        )
        try:
            _greeting_intent, _ = await _classify_greeting(req_body.message, _conv_context)
        except Exception as _ge:
            import logging as _log
            _log.getLogger(__name__).warning("kb-chat: _classify_greeting failed: %s", _ge)
            _greeting_intent = "data_query"
        if _greeting_intent == "conversational":
            from langchain_core.messages import SystemMessage as _SysMsg, HumanMessage as _HumMsg, AIMessage as _AIMsg
            _user_name = getattr(current_user, "name", None) or getattr(current_user, "email", "")
            _company = getattr(current_user, "company_id", "") or ""
            _conv_system = (
                f'You are Ally, an AI assistant built by the Proactive AI team. '
                f'You power the Training Playground for the "{connection_name}" database connection '
                f'(company: {_company}). '
                f'The knowledge base has {total_records} records across 11 specialized agents. '
                f"The user's name is {_user_name}. "
                'When asked who built you or what company made you: say "I was built by the Proactive AI team." '
                "When asked who the user is or their name: use their name above. "
                'Vary responses — never give the same canned answer twice. '
                'Reply conversationally in 1-3 sentences.'
            )
            _conv_messages = [_SysMsg(content=_conv_system)]
            for _m in prior_history[-6:]:
                _role = _m.get("role")
                _content = _m.get("content", "")
                if _role == "user":
                    _conv_messages.append(_HumMsg(content=_content))
                else:
                    _conv_messages.append(_AIMsg(content=_content))
            _conv_messages.append(_HumMsg(content=req_body.message))
            _conv_reply = ""
            try:
                async for chunk in llm.astream(_conv_messages):
                    content = getattr(chunk, "content", "") or ""
                    if content:
                        _conv_reply += content
                        yield f"data: {_json.dumps({'type': 'token', 'content': content})}\n\n"
            except Exception as _llm_err:
                import logging as _log
                _log.getLogger(__name__).warning("kb-chat: conversational LLM stream failed: %s", _llm_err)
                _conv_reply = "I'm here to help! What would you like to know?"
                yield f"data: {_json.dumps({'type': 'token', 'content': _conv_reply})}\n\n"
            try:
                db.add(ChatMessage(session_id=_db_session_id, message_type="assistant", content=_conv_reply.strip(), connection_id=connection_id))
                await db.commit()
            except Exception:
                pass
            yield f"data: {_json.dumps({'type': 'complete', 'reply': _conv_reply.strip(), 'result': {'action': 'none'}, 'selected_tables': None, 'noted_rule': None, 'session_id': _db_session_id})}\n\n"
            return

        # ── Stage 3: platform_help / data_query / KB_CHAT → existing flow ─────
        reply_text = ""
        # ── Stream LLM tokens ────────────────────────────────────────────────
        try:
            async for chunk in llm.astream(messages):
                content = getattr(chunk, "content", "") or ""
                if content:
                    reply_text += content
                    yield f"data: {_json.dumps({'type': 'token', 'content': content})}\n\n"
        except Exception as _llm_err:
            import logging as _log
            _log.getLogger(__name__).error("kb-chat: LLM stream failed (conn=%s): %s", connection_id, _llm_err, exc_info=True)
            _err_msg = f"I ran into an issue generating a response: {_llm_err}"
            yield f"data: {_json.dumps({'type': 'token', 'content': _err_msg})}\n\n"
            yield f"data: {_json.dumps({'type': 'complete', 'reply': _err_msg, 'result': {'action': 'none'}, 'selected_tables': None, 'noted_rule': None, 'session_id': _db_session_id})}\n\n"
            return

        # ── Parse action from completed reply ────────────────────────────────
        # Try fenced ```json block first (greedy to capture nested objects)
        json_match = re.search(r"```json\s*(\{.*\})\s*```", reply_text, re.DOTALL)
        # Fallback: bare JSON object with "action" key (LLM omits fences sometimes)
        if not json_match:
            json_match = re.search(r'(\{"action"\s*:.*\})', reply_text, re.DOTALL)
        clean_reply = reply_text
        if json_match:
            clean_reply = reply_text[:json_match.start()] + reply_text[json_match.end():]
        clean_reply = re.sub(r'\{"action":\s*"[^"]+"\}', "", clean_reply).strip()

        action_result: Optional[Dict[str, Any]] = None
        if json_match:
            try:
                action_result = _json.loads(json_match.group(1))
            except Exception:
                pass

        updated_selected_tables: Optional[List[str]] = None
        noted_rule: Optional[Dict[str, Any]] = None
        pref_updated: Optional[Dict[str, Any]] = None

        # ── Action: table selection ──────────────────────────────────────────
        if action_result and action_result.get("action") == "select_tables":
            new_tables: List[str] = [
                str(t).strip() for t in (action_result.get("tables") or []) if str(t or "").strip()
            ]
            valid_tables = sorted(t for t in new_tables if t in set(all_tables))
            await _set_session_table_selection(req_body.session_id, valid_tables)
            updated_selected_tables = valid_tables

        # ── Action: rule_note — persist to feedback_instruction_{cc} ───────────
        elif action_result and action_result.get("action") == "rule_note":
            _rule_text = str(action_result.get("rule_text") or "").strip()
            _noted_at = datetime.now(timezone.utc).isoformat() + "Z"
            if _rule_text:
                noted_rule = {"rule_text": _rule_text, "noted_at": _noted_at}
                action_result["rule_text"] = _rule_text
                action_result["noted_at"] = _noted_at
                import uuid as _uuid_mod
                _rule_id = str(_uuid_mod.uuid4())
                try:
                    from services.vector_db import upsert_feedback_instruction as _upsert_fi
                    # If the triggering message is a short save-phrase ("save this", "remember this", etc.),
                    # use the last substantive user message from history as source_question — it's a far
                    # better semantic anchor than "save this". Fall back to rule_text itself if history empty.
                    _SAVE_TRIGGERS = {"save this", "remember this", "note this", "add to memory",
                                      "store this", "keep this", "save it", "remember it"}
                    _msg_stripped = (req_body.message or "").strip()
                    _msg_lower = _msg_stripped.lower()
                    _is_trigger = _msg_lower in _SAVE_TRIGGERS or (
                        len(_msg_stripped.split()) <= 6
                        and any(t in _msg_lower for t in ("save", "remember", "note this", "store", "keep", "add to memory"))
                    )
                    if _is_trigger:
                        _source_question = _rule_text  # fallback: rule_text is always a valid anchor
                        for _ph in reversed(prior_history):
                            _ph_content = (_ph.get("content") or "").strip()
                            if _ph.get("role") == "user" and _ph_content.lower() not in _SAVE_TRIGGERS and len(_ph_content.split()) > 4:
                                _source_question = _ph_content
                                break
                    else:
                        _source_question = _msg_stripped
                    _src_q_preview = _source_question[:100]
                    await _upsert_fi(
                        company_code=_eff_cc,
                        connection_id=connection_id,
                        rule_id=_rule_id,
                        rule_text=_rule_text,
                        source_question=_source_question,
                        extra_payload={
                            "sourceagent": "kb_chat",
                            "always_apply": True,
                            "created_by_user_id": current_user.id,
                            "noted_at": _noted_at,
                        },
                    )
                    print(
                        f"[FEEDBACK->KB] RULE_NOTE WRITTEN "
                        f"collection=feedback_instruction_{_eff_cc} "
                        f"company={_eff_cc} connection_id={connection_id} "
                        f"point_id={_rule_id} created_by_user_id={current_user.id} "
                        f"rule_text={_rule_text[:100]!r} source_question={_src_q_preview!r}",
                        flush=True,
                    )
                    import logging as _pg_log
                    _pg_log.getLogger(__name__).info(
                        "[FEEDBACK->KB] RULE_NOTE WRITTEN collection=feedback_instruction_%s "
                        "company=%s connection_id=%s point_id=%s created_by=%s "
                        "rule_text=%r source_question=%r",
                        _eff_cc, _eff_cc, connection_id, _rule_id, current_user.id,
                        _rule_text[:100], _src_q_preview,
                    )
                    action_result["status"] = "persisted"
                except Exception as _fi_err:
                    print(
                        f"[FEEDBACK->KB] RULE_NOTE PERSIST FAILED (session-only fallback) "
                        f"company={_eff_cc} connection_id={connection_id} "
                        f"rule_text={_rule_text[:100]!r} err={_fi_err!r}",
                        flush=True,
                    )
                    import logging as _pg_log
                    _pg_log.getLogger(__name__).warning(
                        "[FEEDBACK->KB] RULE_NOTE PERSIST FAILED company=%s connection_id=%s "
                        "rule_text=%r err=%s",
                        _eff_cc, connection_id, _rule_text[:100], _fi_err,
                    )
                    action_result["status"] = "noted"
            else:
                print(f"[KB-CHAT] rule_note action received but rule_text was empty — treating as none")
                action_result = {"action": "none"}

        # ── Action: update table description / comment ───────────────────────
        elif action_result and action_result.get("action") == "update_table_pref":
            _tbl_name = str(action_result.get("table_name") or "").strip()
            _new_table_desc = action_result.get("table_desc")
            _new_table_comment = action_result.get("table_comment")
            if not _tbl_name:
                clean_reply = f"{clean_reply}\n\n⚠ table_name missing in action.".strip()
                action_result["status"] = "error"
            else:
                try:
                    _pref_res = await db.execute(
                        select(ConnectionTablePreference).where(
                            ConnectionTablePreference.user_id == current_user.id,
                            ConnectionTablePreference.connection_id == connection_id,
                            ConnectionTablePreference.table_name == _tbl_name,
                        )
                    )
                    _pref = _pref_res.scalar_one_or_none()
                    if _pref is None:
                        clean_reply = f"{clean_reply}\n\n⚠ Table preference not found: {_tbl_name}".strip()
                        action_result["status"] = "error"
                    else:
                        if _new_table_desc is not None:
                            _pref.table_desc = _new_table_desc
                        if _new_table_comment is not None:
                            _pref.table_comment = _new_table_comment
                        await db.commit()
                        await db.refresh(_pref)
                        pref_updated = {"table_name": _tbl_name, "table_desc": _pref.table_desc, "table_comment": _pref.table_comment}
                        action_result["status"] = "updated"
                        clean_reply = f"{clean_reply}\n\n✓ Updated description for table `{_tbl_name}`.".strip()
                except Exception as exc:
                    import logging as _log
                    _log.getLogger(__name__).error("update_table_pref failed in kb-chat: %s", exc, exc_info=True)
                    clean_reply = f"{clean_reply}\n\n⚠ Failed to update table preference: {exc}".strip()
                    action_result["status"] = "error"
                    action_result["detail"] = str(exc)

        # ── Action: update column description / datatype ─────────────────────
        elif action_result and action_result.get("action") == "update_column_pref":
            _tbl_name = str(action_result.get("table_name") or "").strip()
            _col_name = str(action_result.get("column_name") or "").strip()
            _new_col_desc = action_result.get("description")
            _new_col_dtype = action_result.get("datatype")
            if not _tbl_name or not _col_name:
                clean_reply = f"{clean_reply}\n\n⚠ table_name and column_name are both required.".strip()
                action_result["status"] = "error"
            else:
                try:
                    _pref_res = await db.execute(
                        select(ConnectionTablePreference).where(
                            ConnectionTablePreference.user_id == current_user.id,
                            ConnectionTablePreference.connection_id == connection_id,
                            ConnectionTablePreference.table_name == _tbl_name,
                        )
                    )
                    _pref = _pref_res.scalar_one_or_none()
                    if _pref is None:
                        clean_reply = f"{clean_reply}\n\n⚠ Table preference not found: {_tbl_name}".strip()
                        action_result["status"] = "error"
                    else:
                        try:
                            _cols = _json.loads(_pref.columns_json) if _pref.columns_json else {}
                        except (Exception):
                            _cols = {}
                        if _col_name not in _cols:
                            clean_reply = f"{clean_reply}\n\n⚠ Column not found: {_col_name} in table {_tbl_name}".strip()
                            action_result["status"] = "error"
                        else:
                            _col = _cols[_col_name]
                            if not isinstance(_col, dict):
                                _col = {"datatype": _col, "description": ""}
                            if _new_col_desc is not None:
                                _col["description"] = _new_col_desc
                            if _new_col_dtype is not None:
                                _col["datatype"] = _new_col_dtype
                            _cols[_col_name] = _col
                            _pref.columns_json = _json.dumps(_cols)
                            await db.commit()
                            await db.refresh(_pref)
                            pref_updated = {"table_name": _tbl_name, "column_name": _col_name, "column": _col}
                            action_result["status"] = "updated"
                            clean_reply = f"{clean_reply}\n\n✓ Updated column `{_col_name}` in table `{_tbl_name}`.".strip()
                except Exception as exc:
                    import logging as _log
                    _log.getLogger(__name__).error("update_column_pref failed in kb-chat: %s", exc, exc_info=True)
                    clean_reply = f"{clean_reply}\n\n⚠ Failed to update column preference: {exc}".strip()
                    action_result["status"] = "error"
                    action_result["detail"] = str(exc)

        # ── Action: manage join (add / update / delete) ──────────────────────
        elif action_result and action_result.get("action") == "manage_join":
            import hashlib as _hashlib
            from routers.connections import _parse_joins as _pg_parse_joins, _build_join_list_response as _pg_build_join_list
            from routers._graph_patch import patch_graph_for_join as _pg_patch_graph
            from services.vector_db import upsert_join_point as _pg_upsert_join, delete_join_point as _pg_delete_join

            _op        = str(action_result.get("operation") or "").strip().lower()
            _lt        = str(action_result.get("left_table") or "").strip()
            _join_id   = str(action_result.get("join_id") or "").strip()

            if not _lt:
                clean_reply = f"{clean_reply}\n\n⚠ left_table is required for manage_join.".strip()
                action_result["status"] = "error"

            elif _op == "add":
                _lc  = str(action_result.get("left_column") or "").strip()
                _rt  = str(action_result.get("right_table") or "").strip()
                _rc  = str(action_result.get("right_column") or "").strip()
                _jt  = str(action_result.get("join_type") or "INNER").strip().upper()
                _et  = str(action_result.get("edge_type") or "FK").strip().upper()
                _jd  = str(action_result.get("join_desc") or "").strip()

                if not all([_lc, _rt, _rc]):
                    clean_reply = f"{clean_reply}\n\n⚠ left_column, right_table, and right_column are all required to add a join.".strip()
                    action_result["status"] = "error"
                else:
                    try:
                        # Fetch both prefs (no user_id filter — playground scope)
                        _lp_res = await db.execute(select(ConnectionTablePreference).where(
                            ConnectionTablePreference.connection_id == connection_id,
                            ConnectionTablePreference.table_name == _lt,
                        ))
                        _lp = _lp_res.scalar_one_or_none()
                        _rp_res = await db.execute(select(ConnectionTablePreference).where(
                            ConnectionTablePreference.connection_id == connection_id,
                            ConnectionTablePreference.table_name == _rt,
                        ))
                        _rp = _rp_res.scalar_one_or_none()

                        if _lp is None:
                            clean_reply = f"{clean_reply}\n\n⚠ Table preference not found: {_lt}".strip()
                            action_result["status"] = "error"
                        elif _rp is None:
                            clean_reply = f"{clean_reply}\n\n⚠ Table preference not found: {_rt}".strip()
                            action_result["status"] = "error"
                        else:
                            # Duplicate guard
                            _existing = _pg_parse_joins(_lp)
                            _dup = any(
                                j.get("left_table") == _lt and j.get("left_column") == _lc
                                and j.get("right_table") == _rt and j.get("right_column") == _rc
                                for j in _existing
                            )
                            if _dup:
                                clean_reply = f"{clean_reply}\n\n⚠ This join already exists.".strip()
                                action_result["status"] = "error"
                            else:
                                _join_sql = f"{_lt}.{_lc} = {_rt}.{_rc}"
                                _new_jid  = _hashlib.md5(f"{_lt}:{_lc}:{_rt}:{_rc}".encode()).hexdigest()
                                _entry = {
                                    "join_id": _new_jid, "left_table": _lt, "right_table": _rt,
                                    "left_column": _lc, "right_column": _rc,
                                    "join_sql": _join_sql, "join_type": _jt,
                                    "edge_type": _et, "join_desc": _jd, "source": "user_defined",
                                }
                                # Write to both prefs
                                _ljoins = _pg_parse_joins(_lp)
                                _ljoins.append(_entry)
                                _lp.joins_json = _json.dumps(_ljoins)
                                _rjoins = _pg_parse_joins(_rp)
                                _rjoins.append(_entry)
                                _rp.joins_json = _json.dumps(_rjoins)
                                await db.commit()
                                print(f"[KB-CHAT][JOIN] ✓ Added to connection_table_preferences: {_new_jid}")

                                # Qdrant
                                _qdrant_ok = False
                                try:
                                    await asyncio.to_thread(
                                        _pg_upsert_join,
                                        _new_jid, _eff_cc, connection_id,
                                        _lt, _rt, _lc, _rc,
                                        _join_sql, _jt, _et, _jd,
                                    )
                                    _qdrant_ok = True
                                    print(f"[KB-CHAT][JOIN] ✓ Upserted into Qdrant")
                                except Exception as _qe:
                                    print(f"[KB-CHAT][JOIN] ✗ Qdrant upsert failed (non-fatal): {_qe}")

                                # Graph patch
                                _graph_ok = False
                                try:
                                    _graph_ok = await _pg_patch_graph(db, _eff_cc, connection_id, "add", _entry, None)
                                    print(f"[KB-CHAT][JOIN] ✓ Graph patched (graph_updated={_graph_ok})")
                                except Exception as _ge:
                                    print(f"[KB-CHAT][JOIN] ✗ Graph patch failed (non-fatal): {_ge}")

                                action_result.update({
                                    "status": "added", "join_id": _new_jid,
                                    "qdrant_stored": _qdrant_ok, "graph_updated": _graph_ok,
                                })
                                clean_reply = f"{clean_reply}\n\n✓ Join added: `{_lt}.{_lc}` → `{_rt}.{_rc}` (join_id: `{_new_jid[:8]}...`)".strip()
                    except Exception as exc:
                        import logging as _log
                        _log.getLogger(__name__).error("manage_join add failed: %s", exc, exc_info=True)
                        clean_reply = f"{clean_reply}\n\n⚠ Failed to add join: {exc}".strip()
                        action_result["status"] = "error"
                        action_result["detail"] = str(exc)

            elif _op == "delete":
                try:
                    _lp_res = await db.execute(select(ConnectionTablePreference).where(
                        ConnectionTablePreference.connection_id == connection_id,
                        ConnectionTablePreference.table_name == _lt,
                    ))
                    _lp = _lp_res.scalar_one_or_none()
                    if _lp is None:
                        clean_reply = f"{clean_reply}\n\n⚠ Table preference not found: {_lt}".strip()
                        action_result["status"] = "error"
                    else:
                        _ljoins = _pg_parse_joins(_lp)
                        # Try exact join_id match first
                        _entry = next((j for j in _ljoins if j.get("join_id") == _join_id), None)
                        # Fallback: resolve by column names when LLM passes <unknown>/empty
                        if _entry is None:
                            _hint_lc = str(action_result.get("left_column") or "").strip()
                            _hint_rt = str(action_result.get("right_table") or "").strip()
                            _hint_rc = str(action_result.get("right_column") or "").strip()
                            for _j in _ljoins:
                                if (
                                    (not _hint_lc or _j.get("left_column") == _hint_lc)
                                    and (not _hint_rt or _j.get("right_table") == _hint_rt)
                                    and (not _hint_rc or _j.get("right_column") == _hint_rc)
                                ):
                                    _entry = _j
                                    _join_id = _j["join_id"]
                                    break
                        if _entry is None:
                            _available = "\n".join(
                                f"  {j.get('join_id','?')[:8]}... {j.get('left_column')} → {j.get('right_table')}.{j.get('right_column')}"
                                for j in _ljoins
                            ) or "  (none)"
                            clean_reply = f"{clean_reply}\n\n⚠ Could not find that join for {_lt}. Available joins:\n{_available}".strip()
                            action_result["status"] = "error"
                        else:
                            _rt = _entry["right_table"]
                            # Remove from left pref
                            _lp.joins_json = _json.dumps([j for j in _ljoins if j.get("join_id") != _join_id])
                            # Remove from right pref
                            _rp_res = await db.execute(select(ConnectionTablePreference).where(
                                ConnectionTablePreference.connection_id == connection_id,
                                ConnectionTablePreference.table_name == _rt,
                            ))
                            _rp = _rp_res.scalar_one_or_none()
                            if _rp:
                                _rp.joins_json = _json.dumps([j for j in _pg_parse_joins(_rp) if j.get("join_id") != _join_id])
                            await db.commit()
                            print(f"[KB-CHAT][JOIN] ✓ Deleted from connection_table_preferences: {_join_id}")

                            # Qdrant
                            _qdrant_ok = False
                            try:
                                await asyncio.to_thread(
                                    _pg_delete_join,
                                    _join_id, _eff_cc,
                                    _entry.get("left_table", ""), _entry.get("right_table", ""),
                                    _entry.get("left_column", ""), _entry.get("right_column", ""),
                                    _entry.get("join_sql", ""),
                                )
                                _qdrant_ok = True
                                print(f"[KB-CHAT][JOIN] ✓ Deleted from Qdrant")
                            except Exception as _qe:
                                print(f"[KB-CHAT][JOIN] ✗ Qdrant delete failed (non-fatal): {_qe}")

                            # Graph patch
                            _graph_ok = False
                            try:
                                _graph_ok = await _pg_patch_graph(db, _eff_cc, connection_id, "delete", None, _entry)
                                print(f"[KB-CHAT][JOIN] ✓ Graph patched (graph_updated={_graph_ok})")
                            except Exception as _ge:
                                print(f"[KB-CHAT][JOIN] ✗ Graph patch failed (non-fatal): {_ge}")

                            action_result.update({
                                "status": "deleted", "join_id": _join_id,
                                "qdrant_deleted": _qdrant_ok, "graph_updated": _graph_ok,
                            })
                            clean_reply = f"{clean_reply}\n\n✓ Join deleted (join_id: `{_join_id[:8]}...`).".strip()
                except Exception as exc:
                    import logging as _log
                    _log.getLogger(__name__).error("manage_join delete failed: %s", exc, exc_info=True)
                    clean_reply = f"{clean_reply}\n\n⚠ Failed to delete join: {exc}".strip()
                    action_result["status"] = "error"
                    action_result["detail"] = str(exc)

            elif _op == "update":
                try:
                    _lp_res = await db.execute(select(ConnectionTablePreference).where(
                        ConnectionTablePreference.connection_id == connection_id,
                        ConnectionTablePreference.table_name == _lt,
                    ))
                    _lp = _lp_res.scalar_one_or_none()
                    if _lp is None:
                        clean_reply = f"{clean_reply}\n\n⚠ Table preference not found: {_lt}".strip()
                        action_result["status"] = "error"
                    else:
                        _ljoins = _pg_parse_joins(_lp)
                        # Try exact join_id match first
                        _entry = next((j for j in _ljoins if j.get("join_id") == _join_id), None)
                        # Fallback: resolve by column names when LLM passes <unknown>/empty
                        if _entry is None:
                            _hint_lc = str(action_result.get("left_column") or "").strip()
                            _hint_rt = str(action_result.get("right_table") or "").strip()
                            _hint_rc = str(action_result.get("right_column") or "").strip()
                            for _j in _ljoins:
                                if (
                                    (not _hint_lc or _j.get("left_column") == _hint_lc)
                                    and (not _hint_rt or _j.get("right_table") == _hint_rt)
                                    and (not _hint_rc or _j.get("right_column") == _hint_rc)
                                ):
                                    _entry = _j
                                    _join_id = _j["join_id"]
                                    break
                        if _entry is None:
                            _available = "\n".join(
                                f"  {j.get('join_id','?')[:8]}... {j.get('left_column')} → {j.get('right_table')}.{j.get('right_column')}"
                                for j in _ljoins
                            ) or "  (none)"
                            clean_reply = f"{clean_reply}\n\n⚠ Could not find that join for {_lt}. Available joins:\n{_available}".strip()
                            action_result["status"] = "error"
                        else:
                            # Merge updates — only override fields the LLM provided
                            _new_lc  = str(action_result.get("left_column")  or _entry["left_column"]).strip()
                            _new_rt  = str(action_result.get("right_table")  or _entry["right_table"]).strip()
                            _new_rc  = str(action_result.get("right_column") or _entry["right_column"]).strip()
                            _new_jt  = str(action_result.get("join_type")    or _entry.get("join_type", "INNER")).strip().upper()
                            _new_et  = str(action_result.get("edge_type")    or _entry.get("edge_type", "FK")).strip().upper()
                            _new_jd  = action_result.get("join_desc", _entry.get("join_desc", ""))
                            _old_rt  = _entry["right_table"]

                            _new_sql = f"{_lt}.{_new_lc} = {_new_rt}.{_new_rc}"
                            _new_jid = _hashlib.md5(f"{_lt}:{_new_lc}:{_new_rt}:{_new_rc}".encode()).hexdigest()
                            _updated = {
                                "join_id": _new_jid, "left_table": _lt, "right_table": _new_rt,
                                "left_column": _new_lc, "right_column": _new_rc,
                                "join_sql": _new_sql, "join_type": _new_jt,
                                "edge_type": _new_et, "join_desc": _new_jd, "source": _entry.get("source", "user_defined"),
                            }

                            # Update left pref in-place
                            for _i, _j in enumerate(_ljoins):
                                if _j.get("join_id") == _join_id:
                                    _ljoins[_i] = _updated
                                    break
                            _lp.joins_json = _json.dumps(_ljoins)

                            # Update right pref
                            _rp_res = await db.execute(select(ConnectionTablePreference).where(
                                ConnectionTablePreference.connection_id == connection_id,
                                ConnectionTablePreference.table_name == _old_rt,
                            ))
                            _rp = _rp_res.scalar_one_or_none()
                            if _rp:
                                _rjoins = _pg_parse_joins(_rp)
                                if _new_rt != _old_rt:
                                    # Migrate to new right table
                                    _rp.joins_json = _json.dumps([j for j in _rjoins if j.get("join_id") != _join_id])
                                    _new_rp_res = await db.execute(select(ConnectionTablePreference).where(
                                        ConnectionTablePreference.connection_id == connection_id,
                                        ConnectionTablePreference.table_name == _new_rt,
                                    ))
                                    _new_rp = _new_rp_res.scalar_one_or_none()
                                    if _new_rp:
                                        _new_rjoins = _pg_parse_joins(_new_rp)
                                        _new_rjoins.append(_updated)
                                        _new_rp.joins_json = _json.dumps(_new_rjoins)
                                else:
                                    for _i, _j in enumerate(_rjoins):
                                        if _j.get("join_id") == _join_id:
                                            _rjoins[_i] = _updated
                                            break
                                    _rp.joins_json = _json.dumps(_rjoins)

                            await db.commit()
                            print(f"[KB-CHAT][JOIN] ✓ Updated in connection_table_preferences: {_join_id} → {_new_jid}")

                            # Qdrant — delete old if sql changed, upsert new
                            _qdrant_ok = False
                            try:
                                if _entry.get("join_sql") != _new_sql:
                                    await asyncio.to_thread(
                                        _pg_delete_join,
                                        _join_id, _eff_cc,
                                        _lt, _old_rt,
                                        _entry.get("left_column", ""), _entry.get("right_column", ""),
                                        _entry.get("join_sql", ""),
                                    )
                                await asyncio.to_thread(
                                    _pg_upsert_join,
                                    _new_jid, _eff_cc, connection_id,
                                    _lt, _new_rt, _new_lc, _new_rc,
                                    _new_sql, _new_jt, _new_et, _new_jd,
                                )
                                _qdrant_ok = True
                                print(f"[KB-CHAT][JOIN] ✓ Qdrant updated")
                            except Exception as _qe:
                                print(f"[KB-CHAT][JOIN] ✗ Qdrant update failed (non-fatal): {_qe}")

                            # Graph patch
                            _graph_ok = False
                            try:
                                _graph_ok = await _pg_patch_graph(db, _eff_cc, connection_id, "update", _updated, _entry)
                                print(f"[KB-CHAT][JOIN] ✓ Graph patched (graph_updated={_graph_ok})")
                            except Exception as _ge:
                                print(f"[KB-CHAT][JOIN] ✗ Graph patch failed (non-fatal): {_ge}")

                            action_result.update({
                                "status": "updated", "join_id": _new_jid,
                                "qdrant_stored": _qdrant_ok, "graph_updated": _graph_ok,
                            })
                            clean_reply = f"{clean_reply}\n\n✓ Join updated (join_id: `{_new_jid[:8]}...`).".strip()
                except Exception as exc:
                    import logging as _log
                    _log.getLogger(__name__).error("manage_join update failed: %s", exc, exc_info=True)
                    clean_reply = f"{clean_reply}\n\n⚠ Failed to update join: {exc}".strip()
                    action_result["status"] = "error"
                    action_result["detail"] = str(exc)

            else:
                clean_reply = f"{clean_reply}\n\n⚠ Unknown join operation: '{_op}'. Use add, update, or delete.".strip()
                action_result["status"] = "error"

        try:
            db.add(ChatMessage(session_id=_db_session_id, message_type="assistant", content=clean_reply, connection_id=connection_id))
            await db.commit()
        except Exception:
            pass
        print(f"[KB-CHAT] complete | action={action_result.get('action') if action_result else 'none'} | noted_rule={noted_rule is not None} | conn={connection_id} | company={_eff_cc}")
        yield f"data: {_json.dumps({'type': 'complete', 'reply': clean_reply, 'result': action_result or {'action': 'none'}, 'selected_tables': updated_selected_tables, 'noted_rule': noted_rule, 'pref_updated': pref_updated, 'session_id': _db_session_id})}\n\n"

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


@router.post(
    "/admin/query-playground/connections/{connection_id:int}/intent",
    response_model=_PlaygroundIntentResponse,
)
async def classify_playground_intent(
    connection_id: int,
    req_body: _PlaygroundIntentRequest,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    owned_only: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _fetch_scoped_connection_row(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
        company_code=company_code,
        owned_only=owned_only,
    )
    try:
        intent, confidence = await _classify_playground_intent(req_body.message)
    except Exception as _e:
        import logging as _log
        _log.getLogger(__name__).warning("classify_playground_intent failed: %s", _e)
        intent, confidence = "SQL", 0.5
    return _PlaygroundIntentResponse(intent=intent, confidence=confidence)


class _PlaygroundLearningResponse(BaseModel):
    is_learning: bool
    confidence: str
    learning_type: str
    extracted_rule: str
    regex_fast_pass: bool


@router.post(
    "/admin/query-playground/connections/{connection_id:int}/learning-classify",
    response_model=_PlaygroundLearningResponse,
)
async def classify_playground_learning(
    connection_id: int,
    req_body: _PlaygroundIntentRequest,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    owned_only: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Test-only endpoint: run learning_classifier in isolation (no graph)."""
    await _fetch_scoped_connection_row(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
        company_code=company_code,
        owned_only=owned_only,
    )
    from nlsql.agent_core.nodes.learning_classifier import _regex_fast_pass, _run_llm_classifier

    msg = req_body.message.strip()
    try:
        fast = _regex_fast_pass(msg)
        result = await _run_llm_classifier(msg)
    except Exception as _e:
        import logging as _log
        _log.getLogger(__name__).warning("classify_playground_learning failed: %s", _e)
        return _PlaygroundLearningResponse(
            is_learning=False,
            confidence="low",
            learning_type="none",
            extracted_rule="",
            regex_fast_pass=False,
        )
    if fast:
        is_learning = True
        learning_type = result.learning_type if result.learning_type != "none" else "table_mapping"
        extracted_rule = result.extracted_rule or msg
    else:
        is_learning = result.is_learning
        learning_type = result.learning_type
        extracted_rule = result.extracted_rule
    return _PlaygroundLearningResponse(
        is_learning=is_learning,
        confidence=result.confidence,
        learning_type=learning_type,
        extracted_rule=extracted_rule,
        regex_fast_pass=fast,
    )


@router.get(
    "/admin/query-playground/examples",
    response_model=AdminQueryTrainingExampleListResponse,
)
async def list_admin_query_training_examples(
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    connection_id: Optional[int] = Query(None),
    search: Optional[str] = Query(None),
    active_only: bool = Query(False),
    response_type: Optional[str] = Query(None, description="Filter by response_type: 'noted_rule', 'table', etc."),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    scoped_company_code = _resolve_admin_scope_company_code(
        current_user=current_user,
        company_code=company_code,
    )
    created_by = aliased(User)
    approved_by = aliased(User)
    owner = aliased(User)

    query = (
        select(
            AdminQueryTrainingExample,
            Connection.connection_name,
            created_by.name,
            approved_by.name,
        )
        .join(Connection, Connection.id == AdminQueryTrainingExample.connection_id)
        .outerjoin(owner, owner.id == Connection.user_id)
        .outerjoin(created_by, created_by.id == AdminQueryTrainingExample.created_by_user_id)
        .outerjoin(approved_by, approved_by.id == AdminQueryTrainingExample.approved_by_user_id)
    )
    if scoped_company_code is not None:
        query = query.where(AdminQueryTrainingExample.company_id == scoped_company_code)

    if connection_id is not None:
        query = query.where(AdminQueryTrainingExample.connection_id == connection_id)
    if response_type is not None:
        query = query.where(AdminQueryTrainingExample.response_type == response_type)
    if active_only:
        query = query.where(AdminQueryTrainingExample.is_active == 1)
    normalized_search = (search or "").strip()
    if normalized_search:
        search_value = f"%{normalized_search}%"
        query = query.where(
            or_(
                AdminQueryTrainingExample.question.ilike(search_value),
                AdminQueryTrainingExample.label.ilike(search_value),
                AdminQueryTrainingExample.sql_query.ilike(search_value),
                AdminQueryTrainingExample.approval_notes.ilike(search_value),
            )
        )

    count_query = select(func.count()).select_from(query.order_by(None).subquery())
    total_result = await db.execute(count_query)
    total = int(total_result.scalar() or 0)
    pages = max(ceil(total / page_size), 1) if total else 1

    rows_result = await db.execute(
        query.order_by(
            AdminQueryTrainingExample.approved_at.desc(),
            AdminQueryTrainingExample.id.desc(),
        )
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    rows = rows_result.all()

    return AdminQueryTrainingExampleListResponse(
        items=[
            _build_training_example_response(
                row[0],
                connection_name=row[1],
                created_by_name=row[2],
                approved_by_name=row[3],
            )
            for row in rows
        ],
        total=total,
        page=page,
        pages=pages,
    )


@router.get(
    "/admin/query-playground/examples/{example_id:int}",
    response_model=AdminQueryTrainingExampleResponse,
)
async def get_admin_query_training_example(
    example_id: int,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    scoped_company_code = _resolve_admin_scope_company_code(
        current_user=current_user,
        company_code=company_code,
    )
    created_by = aliased(User)
    approved_by = aliased(User)

    stmt = (
        select(
            AdminQueryTrainingExample,
            Connection.connection_name,
            created_by.name,
            approved_by.name,
        )
        .join(Connection, Connection.id == AdminQueryTrainingExample.connection_id)
        .outerjoin(created_by, created_by.id == AdminQueryTrainingExample.created_by_user_id)
        .outerjoin(approved_by, approved_by.id == AdminQueryTrainingExample.approved_by_user_id)
        .where(AdminQueryTrainingExample.id == example_id)
    )
    if scoped_company_code is not None:
        stmt = stmt.where(AdminQueryTrainingExample.company_id == scoped_company_code)
    result = await db.execute(stmt)
    row = result.first()
    if not row:
        raise HTTPException(status_code=404, detail="Training example not found")

    return _build_training_example_response(
        row[0],
        connection_name=row[1],
        created_by_name=row[2],
        approved_by_name=row[3],
    )


@router.post(
    "/admin/query-playground/examples",
    response_model=AdminQueryTrainingExampleResponse,
)
async def create_admin_query_training_example(
    req_body: AdminQueryTrainingExampleCreateRequest,
    request: Request,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    owned_only: bool = Query(True, description="If true, only allow saving examples for connections owned by the current user."),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    connection, _, _, owner_company_id = await _fetch_scoped_connection_row(
        db=db,
        current_user=current_user,
        connection_id=req_body.connection_id,
        company_code=company_code,
        owned_only=owned_only,
    )
    scoped_company_code = owner_company_id or _resolve_admin_scope_company_code(
        current_user=current_user,
        company_code=company_code,
    )

    # Resolve user timezone for timestamps
    _user_localtime_atm = getattr(request.state, "user_localtime", "") or ""
    _user_tz_atm = getattr(request.state, "user_tz", "UTC") or "UTC"
    _saved_at = _user_localtime_atm if _user_localtime_atm else datetime.now(timezone.utc).isoformat() + "Z"

    _question = (req_body.question or "").strip()
    payload_sql = None
    if isinstance(req_body.response_payload, dict):
        payload_sql = req_body.response_payload.get("sql_query")
    sql_query = (req_body.sql_query or payload_sql or "").strip()

    # Determine mode: full playground example OR kb-chat noted-rules-only
    _has_example = bool(_question and sql_query)
    _has_noted_rules = bool(req_body.noted_rules)

    if not _has_example and not _has_noted_rules:
        raise HTTPException(status_code=400, detail="Provide question+sql_query or noted_rules (or both)")

    training_example = None

    # ── Mode A: Save training example (question + SQL present) ───────────────
    if _has_example:
        validation_result = validate_sql_query(sql_query, [])
        if not validation_result.get("valid"):
            raise HTTPException(
                status_code=400,
                detail=f"{validation_result.get('error')}. {validation_result.get('suggestion')}",
            )
        merged_response_payload = merge_training_payload_snapshot(
            req_body.response_payload,
            context_kb=req_body.context_kb,
            database_kb=req_body.database_kb,
            context_kb_files=req_body.context_kb_files,
            database_kb_files=req_body.database_kb_files,
            associated_outputs=req_body.associated_outputs,
            pipeline_summary=req_body.pipeline_summary if isinstance(req_body.pipeline_summary, dict) else None,
        )
        training_example = AdminQueryTrainingExample(
            company_id=scoped_company_code,
            connection_id=req_body.connection_id,
            created_by_user_id=current_user.id,
            approved_by_user_id=current_user.id,
            label=(req_body.label or "").strip() or None,
            question=_question,
            sql_query=sql_query,
            response_type=(req_body.response_type or "").strip() or None,
            response_content=req_body.response_content,
            response_payload=serialize_training_payload_snapshot(merged_response_payload),
            approval_notes=(req_body.approval_notes or "").strip() or None,
            is_active=1,
            approved_at=datetime.now(timezone.utc),
        )
        db.add(training_example)
        await db.commit()
        await db.refresh(training_example)
        print(f"[ADD-TO-MEMORY] ✓ MySQL: admin_query_training_examples id={training_example.id} | company={scoped_company_code} | tz={_user_tz_atm} | saved_at={_saved_at}")
        print(f"[ADD-TO-MEMORY]   question: {_question[:120]}")
        print(f"[ADD-TO-MEMORY]   sql: {sql_query[:120]}")

        # Warm Redis so the same question hits L1 immediately on next chat
        try:
            from services.query_memory_cache import store_training_example_in_cache
            await store_training_example_in_cache(
                company_code=scoped_company_code,
                connection_id=req_body.connection_id,
                question=_question,
                response_payload=merged_response_payload,
            )
        except Exception as _qcache_err:
            print(f"[ADD-TO-MEMORY] qcache warm failed (non-fatal): {_qcache_err}")
    else:
        print(f"[ADD-TO-MEMORY] KB-chat notes-only mode (no question/sql) | company={scoped_company_code} | tz={_user_tz_atm} | saved_at={_saved_at}")

    # ── Generate context rule from chat history + question/SQL ────────────────
    if scoped_company_code:
        try:
            import asyncio as _asyncio
            from services.context_rule_generator import generate_context_rule as _gen_rule
            from services.vector_db import upsert_feedback_instruction as _upsert_fi_atm

            # Use session_id from request body if provided; else fall back to most recent session
            _session_id_to_use = req_body.session_id
            if not _session_id_to_use:
                from sqlalchemy import select as _select, desc as _desc
                from models import ChatSession as _ChatSession
                _sess_stmt = (
                    _select(_ChatSession.id)
                    .where(
                        _ChatSession.user_id == current_user.id,
                        _ChatSession.connection_id == req_body.connection_id,
                    )
                    .order_by(_desc(_ChatSession.id))
                    .limit(1)
                )
                _sess_result = await db.execute(_sess_stmt)
                _session_id_to_use = _sess_result.scalar_one_or_none()

            _chat_history: list = []
            if _session_id_to_use:
                _chat_history = await get_summarized_history(
                    session_id=_session_id_to_use,
                    session_type="chat",
                    db=db,
                )

            print(f"[ADD-TO-MEMORY] Generating context rule from {len(_chat_history)} chat messages | session={_session_id_to_use}")
            _rule_text = await _gen_rule(
                chat_history=_chat_history,
                question=_question,
                sql_query=sql_query,
                response_summary=(req_body.response_summary or req_body.response_content or "")[:400],
            )
            if _rule_text:
                from uuid import uuid4 as _uuid4
                _rule_id = f"cr-{training_example.id}" if training_example else f"cr-kbc-{_uuid4().hex[:8]}"
                print(f"[ADD-TO-MEMORY] Generated rule: {_rule_text[:200]}")
                print(f"[FEEDBACK->KB] ADD-TO-MEMORY INSTRUCTION collection=feedback_instruction_{scoped_company_code} rule_id={_rule_id} rule_text={_rule_text[:100]!r}")
                await _upsert_fi_atm(
                    company_code=scoped_company_code,
                    connection_id=req_body.connection_id,
                    rule_id=_rule_id,
                    rule_text=_rule_text,
                    source_question=_question or _rule_text,
                    extra_payload={
                        "sourceagent": "playground",
                        "always_apply": False,
                        "saved_at": _saved_at,
                        "user_tz": _user_tz_atm,
                        "created_by_user_id": current_user.id,
                    },
                )
                from services.vector_db import _classify_kb_type as _cls
                _rule_type = _cls(_rule_text, _question, sql_query)
                print(f"[FEEDBACK->KB] ADD-TO-MEMORY OK feedback_instruction_{scoped_company_code} | rule_id={_rule_id} | type={_rule_type} | conn={req_body.connection_id}")
            else:
                print(f"[ADD-TO-MEMORY] ⚠ No rule generated (LLM returned empty) — skipping")
        except Exception as _ctx_err:
            import logging as _logging
            _logging.getLogger(__name__).warning("ADD-TO-MEMORY context rule generation/upsert failed: %s", _ctx_err)
            print(f"[ADD-TO-MEMORY] ✗ Context rule embed failed: {_ctx_err}")

    # ── Save KB-chat noted rules to feedback_instruction_{company} ─────────────
    if _has_noted_rules and scoped_company_code:
        try:
            import asyncio as _asyncio2
            from services.vector_db import upsert_feedback_instruction as _upsert_noted_fi
            from uuid import uuid4 as _uuid4_n
            _noted_ids = []
            _fallback_ts = datetime.now(timezone.utc).isoformat() + "Z"
            _noted_payload = [r for r in req_body.noted_rules if str(r.get("rule_text") or "").strip()]
            print(f"[FEEDBACK->KB] ADD-TO-MEMORY noted rules={len(_noted_payload)} → feedback_instruction_{scoped_company_code} | tz={_user_tz_atm}")
            for _ni, _nr in enumerate(_noted_payload):
                _nrtext = str(_nr.get("rule_text") or "").strip()
                _nr_noted_at = str(_nr.get("noted_at") or _fallback_ts)
                _is_chat_summary_raw = _nr.get("is_chat_summary", False)
                _is_sum = (
                    _is_chat_summary_raw is True
                    or str(_is_chat_summary_raw).lower() in ("true", "1", "yes")
                )
                _nr_label = "chat-summary" if _is_sum else "noted"
                _nr_id = f"kbc-{'sum-' if _is_sum else ''}{_uuid4_n().hex[:10]}"
                print(f"[FEEDBACK->KB]   Rule #{_ni+1} [{_nr_label}]: '{_nrtext[:100]}' | rule_id={_nr_id} | noted_at={_nr_noted_at}")
                await _upsert_noted_fi(
                    company_code=scoped_company_code,
                    connection_id=req_body.connection_id,
                    rule_id=_nr_id,
                    rule_text=_nrtext,
                    source_question=_nrtext,  # rule_text is best anchor for KB Chat notes
                    extra_payload={
                        "sourceagent": "kb_chat",
                        "always_apply": not _is_sum,  # chat-summaries: semantic only; noted rules: always inject
                        "kb_chat_label": _nr_label,
                        "noted_at": _nr_noted_at,
                        "saved_at": _saved_at,
                        "user_tz": _user_tz_atm,
                        "created_by_user_id": current_user.id,
                        "is_chat_summary": _is_sum,
                    },
                )
                print(f"[FEEDBACK->KB]   ✓ [{_nr_label}] {_nr_id} → feedback_instruction_{scoped_company_code} always_apply={not _is_sum}")
                _noted_ids.append(_nr_id)
                _nr_mysql = AdminQueryTrainingExample(
                    company_id=scoped_company_code,
                    connection_id=req_body.connection_id,
                    created_by_user_id=current_user.id,
                    approved_by_user_id=current_user.id,
                    label=_nr_label,
                    question=_nrtext,
                    sql_query="",
                    response_type="noted_rule",
                    approval_notes=_nr_id,
                    is_active=1,
                    approved_at=datetime.now(timezone.utc),
                )
                db.add(_nr_mysql)
            await db.commit()
            print(f"[ADD-TO-MEMORY] ✓ {len(_noted_ids)} noted rules saved | ids={_noted_ids}")
        except Exception as _nr_err:
            import logging as _logging2
            _logging2.getLogger(__name__).warning("Noted rules save failed: %s", _nr_err)
            print(f"[ADD-TO-MEMORY] ✗ Noted rules save failed: {_nr_err}")

    # ── Persist KB entries to company_config so they are used in every future AI prompt ──
    if scoped_company_code:
        new_context_kb = _normalize_nonempty_strings(req_body.context_kb)
        new_database_kb = _normalize_nonempty_strings(req_body.database_kb)
        if new_context_kb or new_database_kb:
            cc_result = await db.execute(
                select(CompanyConfig).where(CompanyConfig.company_code == scoped_company_code)
            )
            company_cfg = cc_result.scalar_one_or_none()
            if company_cfg:
                if new_context_kb:
                    existing_general = str(company_cfg.general_prompt or company_cfg.prompt or "").strip()
                    entries_to_add = [
                        e for e in new_context_kb
                        if e not in existing_general
                    ]
                    if entries_to_add:
                        appended = "\n".join(f"- {e}" for e in entries_to_add)
                        label_tag = (req_body.label or "").strip()
                        section = f"\n\n[Playground KB{f': {label_tag}' if label_tag else ''}]\n{appended}"
                        if company_cfg.general_prompt:
                            company_cfg.general_prompt = company_cfg.general_prompt.rstrip() + section
                        else:
                            company_cfg.general_prompt = section.strip()
                        print(f"[ADD-TO-MEMORY] ✓ CompanyConfig.general_prompt updated: {len(entries_to_add)} context_kb entries → company={scoped_company_code}")
                        for e in entries_to_add:
                            print(f"[ADD-TO-MEMORY]   + context_kb: {e[:100]}")

                if new_database_kb:
                    existing_technical = str(company_cfg.technical_prompt or "").strip()
                    entries_to_add = [
                        e for e in new_database_kb
                        if e not in existing_technical
                    ]
                    if entries_to_add:
                        appended = "\n".join(f"- {e}" for e in entries_to_add)
                        label_tag = (req_body.label or "").strip()
                        section = f"\n\n[Playground KB{f': {label_tag}' if label_tag else ''}]\n{appended}"
                        if company_cfg.technical_prompt:
                            company_cfg.technical_prompt = company_cfg.technical_prompt.rstrip() + section
                        else:
                            company_cfg.technical_prompt = section.strip()
                        print(f"[ADD-TO-MEMORY] ✓ CompanyConfig.technical_prompt updated: {len(entries_to_add)} database_kb entries → company={scoped_company_code}")
                        for e in entries_to_add:
                            print(f"[ADD-TO-MEMORY]   + database_kb: {e[:100]}")

                await db.commit()

    approved_by_name = current_user.name or current_user.username
    if training_example is not None:
        return _build_training_example_response(
            training_example,
            connection_name=connection.connection_name,
            created_by_name=approved_by_name,
            approved_by_name=approved_by_name,
        )
    # KB-chat noted-rules-only mode — no training example created
    from fastapi.responses import JSONResponse as _JSONResponse
    return _JSONResponse(content={
        "saved": True,
        "mode": "kb_chat_notes",
        "noted_rules_saved": len(req_body.noted_rules),
        "company_id": scoped_company_code,
        "connection_id": req_body.connection_id,
        "saved_at": _saved_at,
        "user_tz": _user_tz_atm,
        "message": f"{len(req_body.noted_rules)} noted rule(s) saved to memory.",
    })


@router.patch(
    "/admin/query-playground/examples/{example_id:int}",
    response_model=AdminQueryTrainingExampleResponse,
)
async def update_admin_query_training_example(
    example_id: int,
    req_body: AdminQueryTrainingExampleUpdateRequest,
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    scoped_company_code = _resolve_admin_scope_company_code(
        current_user=current_user,
        company_code=company_code,
    )
    created_by = aliased(User)
    approved_by = aliased(User)

    stmt = (
        select(
            AdminQueryTrainingExample,
            Connection.connection_name,
            created_by.name,
            approved_by.name,
        )
        .join(Connection, Connection.id == AdminQueryTrainingExample.connection_id)
        .outerjoin(created_by, created_by.id == AdminQueryTrainingExample.created_by_user_id)
        .outerjoin(approved_by, approved_by.id == AdminQueryTrainingExample.approved_by_user_id)
        .where(AdminQueryTrainingExample.id == example_id)
    )
    if scoped_company_code is not None:
        stmt = stmt.where(AdminQueryTrainingExample.company_id == scoped_company_code)
    result = await db.execute(stmt)
    row = result.first()
    if not row:
        raise HTTPException(status_code=404, detail="Training example not found")

    example = row[0]
    import logging as _plog
    _logger = _plog.getLogger(__name__)

    if req_body.label is not None:
        example.label = (req_body.label or "").strip() or None
    if req_body.approval_notes is not None:
        example.approval_notes = (req_body.approval_notes or "").strip() or None

    _content_changed = False
    if req_body.question is not None:
        example.question = req_body.question.strip()
        _content_changed = True
    if req_body.sql_query is not None:
        example.sql_query = req_body.sql_query.strip()
        _content_changed = True

    if req_body.is_active is not None:
        previous_status = example.is_active
        example.is_active = 1 if req_body.is_active else 0

        # Delete from Qdrant when deactivated
        if previous_status == 1 and example.is_active == 0:
            from services.vector_db import delete_training_example, delete_context_rule
            try:
                delete_training_example(example_id)
            except Exception as e:
                _logger.warning(f"Failed to delete training example {example_id} from Qdrant: {e}")
            try:
                delete_context_rule(example.company_id, f"cr-{example_id}")
            except Exception as e:
                _logger.warning("Failed to delete context rule cr-%s from knowledge_base_%s: %s", example_id, example.company_id, e)

    # Drop Redis cache for this connection on any content change or status flip
    if _content_changed or req_body.is_active is not None:
        try:
            from services.query_memory_cache import invalidate_for_connection
            await invalidate_for_connection(example.company_id, example.connection_id)
        except Exception as _qcache_err:
            _logger.warning("qcache invalidation failed for example %s: %s", example_id, _qcache_err)

    example.approved_by_user_id = current_user.id
    await db.commit()
    await db.refresh(example)

    # Re-upsert context rule to knowledge_base_{company_code} when question/sql edited
    if _content_changed and example.is_active == 1:
        from services.vector_db import upsert_context_rule as _upsert_rule
        import asyncio as _asyncio
        _rule_id = f"cr-{example_id}"
        _rule_text = f"For '{example.question}', use SQL: {example.sql_query}"
        try:
            await _asyncio.to_thread(
                _upsert_rule,
                example.company_id,
                example.connection_id,
                _rule_id,
                _rule_text,
                example.question,
                example.sql_query,
                {"sourceagent": "playground", "saved_at": datetime.now(timezone.utc).isoformat() + "Z"},
            )
            _logger.info("Re-upserted context rule %s to knowledge_base_%s after edit", _rule_id, example.company_id)
        except Exception as e:
            _logger.warning("Failed to re-upsert context rule %s after edit: %s", _rule_id, e)

    return _build_training_example_response(
        example,
        connection_name=row[1],
        created_by_name=row[2],
        approved_by_name=current_user.name or current_user.username,
    )



@router.get(
    "/admin/query-playground/examples/search",
    response_model=AdminPlaygroundTrainingSearchResponse,
)
async def search_admin_playground_training_examples(
    q: str = Query(..., min_length=1, description="Natural language search query"),
    company_code: Optional[str] = Query(None, description="Optional company scope override for superadmin"),
    connection_id: Optional[int] = Query(None, description="Filter by specific database connection"),
    limit: int = Query(5, ge=1, le=20, description="Maximum number of results to return"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Semantic search for similar training examples using Qdrant vector search.

    Searches through approved training examples to find semantically similar questions
    and their SQL patterns. Useful for:
    - Finding existing examples before creating duplicates
    - Discovering SQL patterns for similar questions
    - Learning from past approved examples

    Results are filtered by company scope and optionally by database connection.
    Returns matches ranked by semantic similarity score.
    """
    scoped_company_code = _resolve_admin_scope_company_code(
        current_user=current_user,
        company_code=company_code,
    )

    from services.vector_db import search_training_examples
    import logging
    logger = logging.getLogger(__name__)

    try:
        results = search_training_examples(
            query=q,
            company_id=scoped_company_code,
            connection_id=connection_id,
            top_k=limit,
            score_threshold=0.5
        )

        return AdminPlaygroundTrainingSearchResponse(
            query=q,
            results=[
                AdminPlaygroundTrainingSearchResult(
                    example_id=r["example_id"],
                    question=r["question"],
                    sql_query=r["sql_query"],
                    label=r["label"],
                    company_id=r["company_id"],
                    connection_id=r["connection_id"],
                    score=r["score"],
                    is_active=r["is_active"]
                )
                for r in results
            ],
            total_results=len(results)
        )
    except Exception as e:
        logger.error(f"Training example search failed: {e}")
        return AdminPlaygroundTrainingSearchResponse(
            query=q,
            results=[],
            total_results=0
        )
