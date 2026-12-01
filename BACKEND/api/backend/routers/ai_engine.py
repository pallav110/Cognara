import asyncio
import json
import logging
import os
import re
import time
import traceback
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import httpx
import openai

# Local Imports
class DashboardGraphInterrupt(Exception):
    def __init__(self, question: str, options: list, source: str, session_id: int, payload: dict = None):
        self.question = question
        self.options = options
        self.source = source
        self.session_id = session_id
        self.payload = payload or {}
        super().__init__(question)

from config.database import db_manager, get_db
from config.settings import (
    AI_DEBUG_STDOUT,
    AI_MAX_SCHEMA_TABLES_PER_CALL,
    AI_MAX_TABLE_LIST_PREVIEW,
    AI_MAX_TABLE_SEARCH_RESULTS,
)
from core.connection_pool import connection_pool
from core.maven_db_guard import (
    MavenDBAccessRestrictedError,
    format_maven_db_restricted_sse_event,
    resolve_maven_db_restriction,
)
from core.dependencies import get_current_user
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from langchain.agents import create_agent
from langchain.tools import tool
from langchain_community.agent_toolkits import SQLDatabaseToolkit
from langchain_community.utilities import SQLDatabase
from langgraph.errors import GraphRecursionError
from langgraph.types import Command
from models import (
    AdminQueryTrainingExample,
    Chart,
    ChatMessage,
    Connection,
    Dashboard,
    DashboardChatMessage,
    DashboardChatSession,
    DashboardLog,
    DashboardVersion,
    DashboardWidget,
    EcommerceDashboardTemplate,
    EcommerceReportTemplate,
    Report,
    ReportChatMessage,
    ReportVersion,
    ReportWidget,
    User,
)
from prompts.tresmaster_prompt import get_tresmaster_system_prompt
from schemas import (
    AgentQueryRequest,
    AgentStep,
    ChartFilterRequest,
    ChartFilterResponse,
    DashboardChatRequest,
    DashboardChatResponse,
    FilterDefinition,
    FinalSQLResponse,
    IntentResponse,
    ReportChatRequest,
    ReportChatResponse,
    TextResponse,
)
from services.agent_connection_utils import ensure_connection_pool_and_langchain_db
from services.agent_streaming_utils import (
    check_tool_loop_guard,
    emit_grounding_complete_event,
    emit_grounding_start_event,
    emit_llm_token_event,
    emit_node_complete_event,
    emit_pipeline_complete_event,
    emit_thinking_event,
    extract_final_message_from_chain_end,
    run_agent_with_retry,
    wrap_event_generator_with_error_handling,
)
from services.cache import (
    redis_manager,  # If needed for caching, though main logic uses DB mainly
)
from services.chart_suggestions import (
    generate_chart_title,
    get_chart_suggestion,
    get_fallback_chart_suggestion,
    normalize_sql_expression_columns,
    humanize_column,
)
from services.connection_metadata_service import (
    ensure_connection_table_metadata,
    refresh_connection_table_metadata_from_source,
)
from services.document_context import get_company_context_block, get_raw_document_text
from services.feedback_rules import get_relevant_rules
from services.file_ingestion.service import spreadsheet_ingestion_orchestrator
from services.large_db_planning import (
    format_table_discovery_output,
    limit_schema_table_names,
    rank_table_names_for_query,
)
from services.llm_provider import get_llm, get_llm_lite
from services.persona_service import resolve_persona_runtime
from services.query_playground_service import (
    format_admin_query_examples_context,
    format_playground_kb_context,
    get_relevant_admin_query_examples,
)
from services.schema_cache import get_cached_table_names, get_cached_table_schema
from services.sql_guardrails import (
    extract_deprecated_tables_from_context,
    filter_blocked_table_names,
    find_blocked_tables_in_sql,
    get_sql_prompt_guardrails_block,
    validate_read_only_sql,
    validate_sql_query,
)
from services.chart_filter_sql import (
    ChartFilterSqlError,
    build_chart_filter_statement,
)
from services.duckdb_source_executor import (
    execute_query as execute_duckdb_query,
    source_from_connection,
)
from services.table_recommendation_service import ensure_effective_table_names
from services.tres_proxy import (
    TRES_PROXY_RETRY_MESSAGE,
    SchemaOnlyDatabaseAdapter,
    TresProxyError,
    execute_remote_query,
    is_remote_query_proxy_connection,
    is_tres_proxy_user,
    resolve_user_tres_proxy_connection,
)
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, selectinload
from utils.permissions import (
    calculate_connection_permission,
    calculate_effective_permission,
)
from utils.phi_masker import get_phi_audit_summary, mask_phi_in_results
from utils.report_helpers import (
    convert_decimals_for_json,
    convert_report_to_response,
    format_dates_in_data,
)

from routers.dashboards import convert_dashboard_to_response, create_dashboard_log
from routers.insights import extract_data_sample
from routers.shopify import (
    get_shopify_allowed_tables,
    qualify_shopify_tables_in_sql,
    sanitize_shop_to_slug,
)

# ---------------------------------------------------------------------------
# Feature logic: Tresmaster Healthcare TPA mode
# Automatically activates domain-specific system prompt + PHI masking layer
# if the connection name is 'tresmaster'.
# ---------------------------------------------------------------------------


router = APIRouter(tags=["AI Agent"])

dashboard_generation_logger = logging.getLogger("dashboard_generation")
report_generation_logger = logging.getLogger("report_generation")
logger = logging.getLogger(__name__)
AGENT_RECURSION_LIMIT = 50
_SQL_RETRY_PREFIX_RE = re.compile(
    r"^\s*(select|with|insert|update|delete)\b", re.IGNORECASE
)


def _agent_stream_config(recursion_limit: int = AGENT_RECURSION_LIMIT) -> dict:
    """Shared LangGraph safety config to avoid runaway tool loops."""
    return {"recursion_limit": recursion_limit}


from utils.widget_placement import suggest_widget_placement


async def _generate_chart_summary_content(
    *,
    question: str,
    sql_query: str,
    chart_type: str,
    chart_title: str,
    columns: List[str],
    cleaned_data: List[Dict[str, Any]],
    fallback_content: str,
    log_context: str,
) -> str:
    """
    Generate a short markdown summary for a chart result set.
    Falls back to the provided content if summary generation fails.
    """
    if not cleaned_data:
        return fallback_content

    data_summary = extract_data_sample(cleaned_data, limit=15)

    summary_prompt = f"""Chart: {chart_title} ({chart_type})
User question: {question}

{data_summary}

Generate structured insights using the pre-calculated statistics above."""

    try:
        summary_resp = await get_llm_lite().ainvoke(
            [
                {
                    "role": "system",
                    "content": (
                        "You are a friendly data analyst who gives structured, insightful summaries in a warm, engaging tone.\n\n"
                        "STRICT OUTPUT RULES:\n"
                        "1. Format: Strict Markdown only.\n"
                        "2. Structure: Use EXACTLY these headers:\n"
                        "   ## Key Findings\n"
                        "   ## Trends & Patterns\n"
                        "   ## Notable Observations\n"
                        "3. Under each header: use bullet points (- item). Bold (**value**) all key numbers and top names.\n"
                        "4. Write each bullet in a conversational, ChatGPT-like tone — friendly, clear, engaging. NOT dry or robotic.\n"
                        "5. NO introductions, filler sentences, or conclusions outside the headers.\n"
                        "6. NO mention of SQL, tables, columns, databases, or queries.\n"
                        "7. Never say 'the data shows', 'based on the analysis', or similar phrases — just state the insight directly.\n"
                        "8. Target 150–250 words total. Use real numbers from the statistics provided."
                    ),
                },
                {"role": "user", "content": summary_prompt},
            ]
        )
        if summary_resp and summary_resp.content:
            return summary_resp.content.strip()
    except Exception as summary_err:
        log_agent_debug(
            f"{log_context} SUMMARY GENERATION FAILED",
            {"error": str(summary_err)},
        )

    return fallback_content


async def _resolve_effective_table_names_with_timeout(
    *,
    db: AsyncSession,
    user: User,
    connection: Connection,
    available_table_names: List[str],
    timeout_seconds: float,
    context_label: str,
) -> List[str]:
    """
    Resolve effective table names with a hard timeout to avoid stream stalls.
    Falls back to available table names when recommendation refresh is slow/failing.
    """
    if not available_table_names:
        return []
    try:
        return await asyncio.wait_for(
            ensure_effective_table_names(
                db,
                user=user,
                connection=connection,
                available_table_names=available_table_names,
            ),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError:
        try:
            await db.rollback()
        except Exception:
            pass
        log_agent_debug(
            f"{context_label} TABLE_PREF_RESOLUTION_TIMEOUT",
            {
                "connection_id": getattr(connection, "id", None),
                "user_id": getattr(user, "id", None),
                "timeout_seconds": timeout_seconds,
                "available_count": len(available_table_names),
            },
        )
        return available_table_names
    except Exception as exc:
        try:
            await db.rollback()
        except Exception:
            pass
        log_agent_debug(
            f"{context_label} TABLE_PREF_RESOLUTION_FAILED",
            {
                "connection_id": getattr(connection, "id", None),
                "user_id": getattr(user, "id", None),
                "error": str(exc),
                "available_count": len(available_table_names),
            },
        )
        return available_table_names


async def _sanitize_table_names_for_sql_db(
    *,
    table_names: List[str],
    sql_db: Any,
    context_label: str,
    connection_id: Optional[int],
    user_id: Optional[int],
) -> List[str]:
    """
    Drop stale table names that are not present in the live SQLDatabase surface.
    """
    if not table_names or sql_db is None:
        return table_names
    try:
        usable_names = await asyncio.to_thread(sql_db.get_usable_table_names)
        usable_set = {str(name) for name in usable_names}
        filtered = [name for name in table_names if name in usable_set]
        dropped = len(table_names) - len(filtered)
        if dropped > 0:
            log_agent_debug(
                f"{context_label} DROPPED_STALE_INCLUDE_TABLES",
                {
                    "connection_id": connection_id,
                    "user_id": user_id,
                    "requested_count": len(table_names),
                    "kept_count": len(filtered),
                    "dropped_count": dropped,
                    "dropped_sample": [
                        name for name in table_names if name not in usable_set
                    ][:10],
                },
            )
        return filtered
    except Exception as exc:
        log_agent_debug(
            f"{context_label} TABLE_SANITIZE_FAILED",
            {
                "connection_id": connection_id,
                "user_id": user_id,
                "error": str(exc),
                "requested_count": len(table_names),
            },
        )
        return table_names


def _connection_runtime_view(connection: Any) -> Any:
    """
    Return a plain, non-ORM connection object to avoid lazy-load IO after rollbacks.
    """
    return SimpleNamespace(
        id=getattr(connection, "id", None),
        type=getattr(connection, "type", None),
        host=getattr(connection, "host", None),
        port=getattr(connection, "port", None),
        database=getattr(connection, "database", None),
        username=getattr(connection, "username", None),
        encrypted_password=getattr(connection, "encrypted_password", None),
        schema_name=getattr(connection, "schema_name", None),
        connection_name=getattr(connection, "connection_name", None),
    )


def _normalize_prompt_layer(value: Optional[str]) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _build_prompt_layer_block(
    *,
    layer_name: str,
    general_prompt: Optional[str],
    technical_prompt: Optional[str],
) -> str:
    normalized_general = _normalize_prompt_layer(general_prompt)
    normalized_technical = _normalize_prompt_layer(technical_prompt)
    if not normalized_general and not normalized_technical:
        return ""

    block_lines = [f"{layer_name} PROMPT CONTEXT:"]
    if normalized_general:
        block_lines.append(f"- General Prompt: {normalized_general}")
    if normalized_technical:
        block_lines.append(f"- Technical Prompt: {normalized_technical}")
    return "\n".join(block_lines)


async def _get_combined_prompt_context_block_for_identity(
    db: AsyncSession,
    *,
    company_code: Optional[str],
    user_id: Optional[int],
    query_text: Optional[str],
) -> str:
    blocks: List[str] = []

    if company_code and user_id:
        try:
            resolution = await resolve_persona_runtime(
                db,
                company_code=company_code,
                user_id=user_id,
            )
            category = resolution.get("category")
            company_config = resolution.get("company_config")
            user_preference = resolution.get("user_preference")

            prompt_layers = [
                _build_prompt_layer_block(
                    layer_name="INDUSTRY",
                    general_prompt=getattr(category, "general_prompt", None),
                    technical_prompt=getattr(category, "technical_prompt", None),
                ),
                _build_prompt_layer_block(
                    layer_name="COMPANY",
                    general_prompt=(
                        getattr(company_config, "general_prompt", None)
                        or getattr(company_config, "prompt", None)
                    ),
                    technical_prompt=getattr(company_config, "technical_prompt", None),
                ),
                _build_prompt_layer_block(
                    layer_name="USER",
                    general_prompt=getattr(user_preference, "general_prompt", None),
                    technical_prompt=getattr(user_preference, "technical_prompt", None),
                ),
            ]
            resolved_prompt_layers = [block for block in prompt_layers if block]
            if resolved_prompt_layers:
                blocks.append(
                    "PROMPT HIERARCHY (precedence: USER overrides COMPANY overrides INDUSTRY when they conflict):\n"
                    + "\n\n".join(resolved_prompt_layers)
                )
        except Exception as exc:
            logging.warning(
                "Failed to resolve persona prompt hierarchy for user %s: %s",
                user_id,
                exc,
            )

    company_context_block = await get_company_context_block(
        db, company_code, query_text
    )
    if company_context_block:
        blocks.append(company_context_block.strip())

    return "\n\n".join(block for block in blocks if block)


async def _get_combined_prompt_context_block(
    db: AsyncSession,
    current_user: User,
    query_text: Optional[str],
) -> str:
    return await _get_combined_prompt_context_block_for_identity(
        db,
        company_code=getattr(current_user, "company_id", None),
        user_id=getattr(current_user, "id", None),
        query_text=query_text,
    )


async def _resolve_deprecated_tables_from_company_context(
    db: AsyncSession,
    *,
    company_code: Optional[str],
    user_id: Optional[int] = None,
    query_text: Optional[str],
    preloaded_company_context_block: Optional[str] = None,
) -> List[str]:
    """
    Resolve deprecated/unused table names from both onboarding text and
    semantically retrieved company document context (Qdrant).
    """
    if not company_code:
        return []

    context_fragments: List[str] = []
    raw_doc_text = await get_raw_document_text(db, company_code)
    if raw_doc_text:
        context_fragments.append(raw_doc_text)

    company_context_block = (preloaded_company_context_block or "").strip()
    if not company_context_block:
        # Explicit retrieval query to pull exclusion/deprecation sections from docs.
        retrieval_query = (
            "table exclusion list deprecated unused inactive tables do not use"
        )
        if query_text and query_text.strip():
            retrieval_query = f"{query_text.strip()} {retrieval_query}"

        if user_id:
            company_context_block = (
                await _get_combined_prompt_context_block_for_identity(
                    db,
                    company_code=company_code,
                    user_id=user_id,
                    query_text=retrieval_query,
                )
            )
        else:
            company_context_block = await get_company_context_block(
                db,
                company_code,
                retrieval_query,
            )
    if company_context_block:
        context_fragments.append(company_context_block)

    if not context_fragments:
        return []

    combined_context = "\n\n".join(context_fragments)
    return extract_deprecated_tables_from_context(combined_context)


# Simple error logger helper
def _safe_exception_message(error: Exception) -> str:
    """
    Safely extract an exception message without touching lazy/async attrs
    that can emit runtime warnings in some SDK exception objects.
    """
    if error is None:
        return ""
    try:
        args = getattr(error, "args", None)
        if args:
            first = args[0]
            if isinstance(first, str):
                return first
            return repr(first)
    except Exception:
        pass
    try:
        return repr(error)
    except Exception:
        return f"<{type(error).__name__}>"


def log_error(message: str, error: Exception):
    print(f"[ERROR] {message}: {_safe_exception_message(error)}")


def log_agent_debug(message: str, data: Any = None):
    """Log debugging information to a text file."""
    try:
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        log_entry = f"[{timestamp}] {message}\n"
        if data:
            try:
                log_entry += f"{json.dumps(data, indent=2, default=str)}\n"
            except Exception:
                log_entry += f"{str(data)}\n"
        log_entry += "-" * 50 + "\n"

        with open("agent_log.txt", "a", encoding="utf-8") as f:
            f.write(log_entry)
        if AI_DEBUG_STDOUT:
            try:
                rendered = json.dumps(data, default=str) if data is not None else ""
            except Exception:
                rendered = str(data)
            suffix = f" | {rendered}" if rendered else ""
            print(f"[AI_DEBUG] {message}{suffix}", flush=True)
    except Exception as e:
        print(f"Failed to write to agent_log.txt: {e}")


def log_tres_stdout(message: str, data: Any = None):
    """Mirror high-signal Tres debug events to container stdout."""
    try:
        if data is None:
            print(f"[TRES_PROXY_DEBUG] {message}", flush=True)
            return
        try:
            rendered = json.dumps(data, default=str)
        except Exception:
            rendered = str(data)
        print(f"[TRES_PROXY_DEBUG] {message} | {rendered}", flush=True)
    except Exception as e:
        print(f"[TRES_PROXY_DEBUG] logging failure: {e}", flush=True)


def _deprecated_tables_block_message(blocked_tables: List[str]) -> str:
    """User-facing message when SQL references deprecated/unused tables."""
    unique_tables = sorted({t.lower() for t in blocked_tables})
    listed = ", ".join(f"`{name}`" for name in unique_tables)
    return (
        f"I can't use deprecated or inactive tables in queries: {listed}. "
        "Please ask using active business tables only."
    )


def _proxy_workflow_message(workflow_name: str) -> str:
    return (
        f"{workflow_name} does not yet support proxy-backed connections. "
        "Use the main AI query/chat flow for TRES requests."
    )


def _tres_connection_failure_message(error: Optional[Exception] = None) -> str:
    if isinstance(error, TresProxyError):
        return error.user_message
    return TRES_PROXY_RETRY_MESSAGE


def _friendly_connection_issue_message() -> str:
    return (
        "I'm having trouble reaching the connected data source right now. "
        "Please retry in a moment, or ask me to narrow the request and I will keep helping."
    )


def _friendly_processing_issue_message() -> str:
    return (
        "I wasn't able to complete that just now. "
        "Please try again in a moment, or ask me to take a smaller step."
    )


def _friendly_query_planning_message() -> str:
    return (
        "I couldn't build a safe query for that request yet. "
        "Please rephrase it, mention the business metric you need, or ask a narrower follow-up."
    )


def _friendly_query_execution_message() -> str:
    return (
        "I couldn't complete that against the connected data just now. "
        "Please retry, narrow the request, or ask me to break it into smaller steps."
    )


def _friendly_schema_refreshed_retry_message() -> str:
    return (
        "I hit a schema mismatch while preparing that answer, so I refreshed this connection's schema and cache automatically. "
        "Please retry the same request now."
    )


def _friendly_schema_auto_retry_failed_message() -> str:
    return (
        "I hit a schema mismatch, refreshed this connection's schema and cache, and retried once automatically. "
        "It still did not complete cleanly, so please retry the same request now or narrow it slightly."
    )


def _friendly_schema_refresh_failed_message() -> str:
    return (
        "I hit a schema mismatch while preparing that answer, and I couldn't refresh the connection metadata automatically. "
        "Please retry shortly, or refresh the connection schema and try again."
    )


def _friendly_unselected_tables_message(table_names: List[str]) -> str:
    normalized_names = []
    seen = set()
    for raw_name in table_names or []:
        table_name = str(raw_name or "").strip().strip("`").strip('"').strip("'")
        lowered = table_name.lower()
        if not table_name or lowered in seen:
            continue
        seen.add(lowered)
        normalized_names.append(table_name)

    if not normalized_names:
        return (
            "The answer appears to require tables that are not currently selected for this connection. "
            "Please update the selected tables and retry."
        )

    listed = ", ".join(f"`{table_name}`" for table_name in normalized_names)
    return (
        f"The answer appears to require table(s) that are not currently selected for this connection: {listed}. "
        "Please update the selected tables and retry."
    )


def _friendly_timeout_message() -> str:
    return (
        "That took longer than expected. "
        "Please try a narrower question or a shorter date range, and I'll keep helping."
    )


def _normalize_sql_table_name(value: Optional[str]) -> str:
    return str(value or "").strip().strip("`").strip('"').strip("'").lower()


def _extract_referenced_tables_from_sql(sql_query: str) -> List[str]:
    if not sql_query:
        return []
    pattern = re.compile(
        r'(?:FROM|JOIN)\s+(?:`|"|\')?([A-Za-z0-9_.]+)(?:`|"|\')?',
        re.IGNORECASE,
    )
    ordered_tables: List[str] = []
    seen = set()
    for match in pattern.findall(sql_query):
        normalized = _normalize_sql_table_name(match)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        ordered_tables.append(str(match).strip())
    return ordered_tables


def _classify_referenced_table_scope(
    *,
    referenced_tables: List[str],
    available_tables: List[str],
    selected_tables: List[str],
) -> Dict[str, List[str]]:
    normalized_available = {
        _normalize_sql_table_name(table_name)
        for table_name in available_tables or []
        if _normalize_sql_table_name(table_name)
    }
    normalized_selected = {
        _normalize_sql_table_name(table_name)
        for table_name in selected_tables or []
        if _normalize_sql_table_name(table_name)
    }

    not_selected: List[str] = []
    unknown: List[str] = []
    for table_name in referenced_tables or []:
        normalized = _normalize_sql_table_name(table_name)
        if not normalized:
            continue
        if normalized in normalized_available and normalized not in normalized_selected:
            not_selected.append(table_name)
        elif normalized not in normalized_available:
            unknown.append(table_name)

    return {
        "not_selected": not_selected,
        "unknown": unknown,
    }


def _looks_like_schema_or_table_error(error: Exception) -> bool:
    error_text = str(error or "").lower()
    markers = [
        "does not exist",
        "doesn't exist",
        "unknown table",
        "unknown column",
        "undefined table",
        "undefined column",
        "no such table",
        "no such column",
        "invalid column",
        "invalid identifier",
        "relation",
    ]
    return any(marker in error_text for marker in markers)


async def _handle_schema_or_table_scope_fallback(
    *,
    db: AsyncSession,
    current_user: User,
    connection: Connection,
    sql_query: str,
) -> str:
    result = await _resolve_schema_or_table_scope_fallback_result(
        db=db,
        current_user=current_user,
        connection=connection,
        sql_query=sql_query,
    )
    return str(result["message"])


async def _resolve_schema_or_table_scope_fallback_result(
    *,
    db: AsyncSession,
    current_user: User,
    connection: Connection,
    sql_query: str,
) -> Dict[str, Any]:
    # TODO: move this backend-owned fallback into the future agentic recovery layer
    # so the runtime can decide whether to refresh, retry, or ask the user.
    referenced_tables = _extract_referenced_tables_from_sql(sql_query)

    try:
        refresh_result = await refresh_connection_table_metadata_from_source(
            db,
            user=current_user,
            connection=connection,
            refresh_recommendations=True,
        )
    except Exception as refresh_error:
        log_agent_debug(
            "AUTO SCHEMA REFRESH FAILED",
            {
                "connection_id": getattr(connection, "id", None),
                "user_id": getattr(current_user, "id", None),
                "sql_query": sql_query,
                "error": str(refresh_error),
            },
        )
        return {
            "status": "refresh_failed",
            "message": _friendly_schema_refresh_failed_message(),
        }

    refreshed_available_tables = [
        str(entry.get("table_name"))
        for entry in refresh_result.get("tables", [])
        if entry.get("table_name")
    ]
    refreshed_selected_tables = await ensure_effective_table_names(
        db,
        user=current_user,
        connection=connection,
        available_table_names=refreshed_available_tables,
    )
    table_scope_state = _classify_referenced_table_scope(
        referenced_tables=referenced_tables,
        available_tables=refreshed_available_tables,
        selected_tables=refreshed_selected_tables,
    )

    log_agent_debug(
        "AUTO SCHEMA REFRESH COMPLETED",
        {
            "connection_id": getattr(connection, "id", None),
            "user_id": getattr(current_user, "id", None),
            "referenced_tables": referenced_tables,
            "available_tables_after_refresh": refreshed_available_tables[:20],
            "selected_tables_after_refresh": refreshed_selected_tables[:20],
            "table_scope_state": table_scope_state,
            "metadata_status": refresh_result.get("metadata_status"),
            "schema_changed": refresh_result.get("schema_changed"),
        },
    )

    if table_scope_state["not_selected"]:
        return {
            "status": "not_selected",
            "message": _friendly_unselected_tables_message(
                table_scope_state["not_selected"]
            ),
        }
    return {
        "status": "schema_refreshed",
        "message": _friendly_schema_refreshed_retry_message(),
    }


async def _resolve_sql_execution_error_outcome(
    *,
    db: AsyncSession,
    current_user: User,
    connection: Connection,
    sql_query: str,
    error: Exception,
    is_proxy_connection: bool,
) -> Dict[str, Any]:
    if _looks_like_schema_or_table_error(error):
        if is_proxy_connection:
            log_tres_stdout(
                "Tres proxy SQL execution looked like schema drift; attempting schema refresh fallback",
                {
                    "connection_id": getattr(connection, "id", None),
                    "user_id": getattr(current_user, "id", None),
                    "error_type": type(error).__name__,
                    "error": str(error),
                },
            )
        fallback_result = await _resolve_schema_or_table_scope_fallback_result(
            db=db,
            current_user=current_user,
            connection=connection,
            sql_query=sql_query,
        )
        return {
            "message": fallback_result["message"],
            "auto_retry": fallback_result.get("status") == "schema_refreshed",
            "status": fallback_result.get("status"),
        }

    if is_proxy_connection:
        log_tres_stdout(
            "Returning generic Tres connection error after proxy SQL execution failure",
            {
                "connection_id": getattr(connection, "id", None),
                "user_id": getattr(current_user, "id", None),
                "error_type": type(error).__name__,
                "error": str(error),
            },
        )
        return {
            "message": _tres_connection_failure_message(error),
            "auto_retry": False,
            "status": "proxy_failure",
        }

    return {
        "message": _friendly_query_execution_message(),
        "auto_retry": False,
        "status": "query_execution_failure",
    }


async def _resolve_sql_execution_error_content(
    *,
    db: AsyncSession,
    current_user: User,
    connection: Connection,
    sql_query: str,
    error: Exception,
    is_proxy_connection: bool,
) -> str:
    outcome = await _resolve_sql_execution_error_outcome(
        db=db,
        current_user=current_user,
        connection=connection,
        sql_query=sql_query,
        error=error,
        is_proxy_connection=is_proxy_connection,
    )
    return str(outcome["message"])


def _resolve_schema_auto_retry_decision(
    *,
    outcome_message: str,
    outcome_auto_retry: bool,
    schema_auto_retry_used: bool,
) -> Dict[str, Any]:
    if outcome_auto_retry and not schema_auto_retry_used:
        return {
            "should_retry": True,
            "message": outcome_message,
        }
    if outcome_auto_retry and schema_auto_retry_used:
        return {
            "should_retry": False,
            "message": _friendly_schema_auto_retry_failed_message(),
        }
    return {
        "should_retry": False,
        "message": outcome_message,
    }


def _build_schema_auto_retry_instruction(
    *,
    failed_sql_query: str,
    error: Exception,
) -> str:
    normalized_sql = " ".join((failed_sql_query or "").split())[:1200]
    return (
        "The previous SQL attempt failed because the connection schema had drifted and metadata was refreshed automatically. "
        "Re-read the latest table list and schema before generating SQL again. "
        "Do not reuse the previous SQL if it references stale columns or tables.\n"
        f"Previous failed SQL: {normalized_sql}\n"
        f"Failure details: {str(error)}"
    )


def _classify_streaming_error(e: Exception) -> str:
    """
    Returns a user-friendly message based on the specific error type encountered
    during agent streaming. Covers network, API, syntax, and connection errors.
    """
    error_str = str(e).lower()

    # OpenAI / LLM API errors
    if isinstance(e, openai.APIConnectionError):
        return (
            "I'm having trouble connecting to the AI service right now. "
            "Please try again in a moment, or rephrase your question."
        )
    if isinstance(e, openai.RateLimitError):
        return (
            "The AI service is temporarily at capacity. "
            "Please wait a few seconds and try your query again."
        )
    if isinstance(e, openai.APITimeoutError):
        return (
            "The AI service took too long to respond. "
            "Try asking a simpler or more specific question."
        )
    if isinstance(e, openai.BadRequestError):
        return (
            "I encountered an issue processing that request. "
            "Please try rephrasing your question or breaking it into smaller steps."
        )
    if hasattr(openai, "AuthenticationError") and isinstance(
        e, openai.AuthenticationError
    ):
        return (
            "There's a configuration issue with the AI service. "
            "Please contact support if this continues."
        )

    # Network / HTTP errors
    if isinstance(
        e, (httpx.ConnectError, httpx.NetworkError, httpx.RemoteProtocolError)
    ):
        return (
            "I lost connectivity during that request. "
            "Please check your connection and try again."
        )
    if isinstance(e, httpx.TimeoutException):
        return _friendly_timeout_message()

    # Python syntax errors (e.g. in generated/evaluated code)
    if isinstance(e, SyntaxError):
        return (
            "I ran into a syntax issue while processing that query. "
            "Please try rephrasing it or asking a more specific question."
        )

    # DB / connection errors
    if isinstance(e, ConnectionError) or "connection" in error_str:
        return _friendly_connection_issue_message()
    if "timeout" in error_str or "timed out" in error_str:
        return _friendly_timeout_message()
    if "syntax" in error_str or "parse error" in error_str:
        return (
            "I encountered a query syntax issue. "
            "Please try a different phrasing or a narrower question."
        )
    if "network" in error_str or "unreachable" in error_str or "reset" in error_str:
        return (
            "I'm experiencing a network issue. "
            "Please try again in a moment or try a different query."
        )

    # Fallback
    return _friendly_processing_issue_message()


def _friendly_loop_limit_message() -> str:
    return (
        "I got stuck while reasoning through that request. "
        "Please retry with a narrower question, and I can take it step by step."
    )


def _assistant_answer_payload(content: Optional[str]) -> Dict[str, str]:
    normalized = str(content or "").strip() or _friendly_processing_issue_message()
    return {
        "response_type": "answer",
        "content": normalized,
    }


def _final_assistant_answer_event(
    *,
    step: int,
    content: Optional[str],
    message: str = "Complete",
    step_type: str = "final_answer",
    phase: Optional[str] = "synthesis",
) -> str:
    return AgentStep(
        step=step,
        message=message,
        is_final=True,
        step_type=step_type,
        phase=phase,
        status="done",
        payload=_assistant_answer_payload(content),
    ).model_dump_json()


async def _prepare_proxy_assistant_langchain_db(
    *,
    db: AsyncSession,
    current_user: User,
    connection: Connection,
    workflow_name: str,
) -> tuple[SchemaOnlyDatabaseAdapter, List[Dict[str, Any]]]:
    metadata_bundle = await ensure_connection_table_metadata(
        db,
        user=current_user,
        connection=connection,
    )
    proxy_tables = metadata_bundle.get("tables", [])
    metadata_status = metadata_bundle.get("metadata_status")
    cache_status = metadata_bundle.get("cache_status")

    log_tres_stdout(
        "Loaded proxy schema metadata for assistant workflow",
        {
            "workflow": workflow_name,
            "connection_id": connection.id,
            "user_id": current_user.id,
            "metadata_status": metadata_status,
            "cache_status": cache_status,
            "table_count": len(proxy_tables),
            "sample_tables": [
                str(entry.get("table_name"))
                for entry in proxy_tables[:5]
                if entry.get("table_name")
            ],
        },
    )

    if not proxy_tables:
        raise TresProxyError(
            f"Proxy schema metadata is not ready for {workflow_name}.",
        )

    available_table_names = [
        str(entry.get("table_name"))
        for entry in proxy_tables
        if entry.get("table_name")
    ]
    selected_table_names = await ensure_effective_table_names(
        db,
        user=current_user,
        connection=connection,
        available_table_names=available_table_names,
    )
    filtered_proxy_tables = [
        entry
        for entry in proxy_tables
        if entry.get("table_name") in selected_table_names
    ]

    if selected_table_names:
        log_tres_stdout(
            "Using Tres proxy tables for assistant workflow",
            {
                "workflow": workflow_name,
                "connection_id": connection.id,
                "available_table_count": len(available_table_names),
                "effective_table_count": len(selected_table_names),
                "sample_tables": selected_table_names[:10],
            },
        )

    effective_tables = filtered_proxy_tables or proxy_tables
    return (
        SchemaOnlyDatabaseAdapter(dialect="mysql", tables=effective_tables),
        effective_tables,
    )


def _sanitize_sql_quoting(sql_query: str, connection_type: str) -> str:
    """Convert MySQL-style backtick identifiers to double-quoted for non-MySQL engines."""
    if connection_type == "mysql":
        return sql_query
    import re
    return re.sub(r"`([^`]+)`", r'"\1"', sql_query)


def _apply_postgres_casts(sql: str) -> str:
    """Add ::timestamptz casts to date/time function arguments that are quoted column refs.

    Text-stored timestamp columns (common in MongoDB-migrated schemas) cause
    date_trunc/DATE_PART/EXTRACT to fail without an explicit cast.
    Only patches cases that don't already have a :: cast.
    """
    import re
    # date_trunc('period', "col") → date_trunc('period', "col"::timestamptz)
    sql = re.sub(
        r'(date_trunc\s*\(\s*\'[^\']+\'\s*,\s*)("[\w]+")\s*(?!:)',
        r'\1\2::timestamptz',
        sql, flags=re.IGNORECASE
    )
    # DATE_PART('part', "col") → DATE_PART('part', "col"::timestamptz)
    sql = re.sub(
        r'(DATE_PART\s*\(\s*\'[^\']+\'\s*,\s*)("[\w]+")\s*(?!:)',
        r'\1\2::timestamptz',
        sql, flags=re.IGNORECASE
    )
    # EXTRACT(PART FROM "col") → EXTRACT(PART FROM "col"::timestamptz)
    sql = re.sub(
        r'(EXTRACT\s*\(\s*\w+\s+FROM\s+)("[\w]+")\s*(?!:)',
        r'\1\2::timestamptz',
        sql, flags=re.IGNORECASE
    )
    return sql


async def _execute_sql_for_ai_workflow(
    *,
    db: AsyncSession,
    current_user: User,
    connection: Connection,
    sql_query: str,
    workflow_name: str,
    schema_to_use: Optional[str] = None,
) -> List[Dict[str, Any]]:
    connection_type = str(getattr(connection, "type", "") or "").lower()
    sql_query = _sanitize_sql_quoting(sql_query, connection_type)
    if connection_type == "postgresql":
        sql_query = _apply_postgres_casts(sql_query)
    if connection_type in {"excel", "gsheet"}:
        execution_result = await spreadsheet_ingestion_orchestrator.execute_query(
            db,
            connection=connection,
            user=current_user,
            query=sql_query,
        )
        return execution_result.rows

    if is_remote_query_proxy_connection(connection):
        started_at = time.perf_counter()
        rows = await execute_remote_query(connection, sql_query)
        elapsed_ms = int((time.perf_counter() - started_at) * 1000)
        log_tres_stdout(
            "Executed proxy SQL for AI workflow",
            {
                "workflow": workflow_name,
                "connection_id": connection.id,
                "row_count": len(rows),
                "elapsed_ms": elapsed_ms,
                "query_preview": " ".join((sql_query or "").split())[:180],
            },
        )
        return rows

    if connection.id not in connection_pool.pools:
        connection_details = {
            "type": connection.type,
            "host": connection.host,
            "port": connection.port,
            "database": connection.database,
            "username": connection.username,
            "encrypted_password": connection.encrypted_password,
        }
        established = await connection_pool.establish_connection(
            connection.id, connection_details
        )
        if not established:
            raise ConnectionError("Failed to establish database connection pool.")

    def execute_query_sync() -> List[Dict[str, Any]]:
        from utils.query_timeout import apply_statement_timeout, estimate_query_timeout_seconds

        timeout_s = estimate_query_timeout_seconds(sql_query)
        with connection_pool.pools[connection.id]["pool"].connect() as pool_conn:
            apply_statement_timeout(pool_conn, timeout_s)
            if connection_type == "postgresql" and schema_to_use:
                safe_schema = schema_to_use.replace('"', '""')
                pool_conn.execute(text(f'SET search_path TO "{safe_schema}"'))
            result = pool_conn.execute(text(sql_query))
            return [dict(row) for row in result.mappings().all()]

    return await asyncio.to_thread(execute_query_sync)


def _looks_like_sql_message(content: Optional[str]) -> bool:
    normalized = str(content or "").strip()
    return bool(normalized and _SQL_RETRY_PREFIX_RE.match(normalized))


def _is_transient_assistant_message(content: Optional[str]) -> bool:
    normalized = str(content or "").strip()
    if not normalized:
        return False

    exact_matches = {
        _friendly_connection_issue_message(),
        _friendly_processing_issue_message(),
        _friendly_query_planning_message(),
        _friendly_query_execution_message(),
        _friendly_timeout_message(),
        _friendly_loop_limit_message(),
        TRES_PROXY_RETRY_MESSAGE,
    }
    if normalized in exact_matches:
        return True

    transient_prefixes = (
        "I got stuck repeating the same planning step",
        "I hit a planning loop while building your query",
        "I'm sorry, I am a specialized BI assistant.",
    )
    return any(normalized.startswith(prefix) for prefix in transient_prefixes)


def _is_retryable_assistant_message(content: Optional[str]) -> bool:
    normalized = str(content or "").strip()
    if not normalized:
        return False

    exact_matches = {
        _friendly_connection_issue_message(),
        _friendly_processing_issue_message(),
        _friendly_query_planning_message(),
        _friendly_query_execution_message(),
        _friendly_timeout_message(),
        _friendly_loop_limit_message(),
        TRES_PROXY_RETRY_MESSAGE,
    }
    if normalized in exact_matches:
        return True

    retryable_prefixes = (
        "I got stuck repeating the same planning step",
        "I hit a planning loop while building your query",
    )
    return any(normalized.startswith(prefix) for prefix in retryable_prefixes)


def _is_retryable_agent_exception(error: Exception) -> bool:
    if isinstance(error, asyncio.CancelledError):
        return False
    if isinstance(error, GraphRecursionError):
        return False
    if isinstance(error, TresProxyError):
        return False
    if isinstance(error, (asyncio.TimeoutError, TimeoutError, ConnectionError)):
        return True

    normalized = f"{type(error).__name__}: {_safe_exception_message(error)}".lower()
    retryable_markers = (
        "timeout",
        "timed out",
        "temporarily unavailable",
        "service unavailable",
        "internal server error",
        "server disconnected",
        "connection reset",
        "connection aborted",
        "connection error",
        "api connection",
        "rate limit",
        "too many requests",
        "overloaded",
        "try again",
        "transport",
        "eof",
        "did not produce a final response",
        "failed to generate a structured sql response",
    )
    return any(marker in normalized for marker in retryable_markers)


def _internal_retry_instruction(workflow_name: str) -> str:
    return (
        f"INTERNAL RETRY INSTRUCTION FOR {workflow_name}: "
        "The previous attempt failed due to a transient assistant/runtime issue. "
        "Retry once, avoid repeating the same failed tool path, and finish with a concrete final answer."
    )


def _derive_dashboard_tool_success_message(raw_tool_output: Any) -> Optional[str]:
    normalized_output = (
        raw_tool_output.content
        if hasattr(raw_tool_output, "content")
        else raw_tool_output
    )
    if not isinstance(normalized_output, str):
        return None
    try:
        parsed = json.loads(normalized_output)
    except (TypeError, json.JSONDecodeError, ValueError):
        return None

    if parsed.get("status") != "success":
        return None

    action = parsed.get("action")
    if action == "added":
        return "The new widget has been successfully added to your dashboard."
    if action == "modified":
        return "The widget has been successfully updated on your dashboard."
    return "The dashboard has been successfully updated."


def _derive_report_tool_success_message(
    last_modifying_tool_output: Any,
) -> Optional[str]:
    if not isinstance(last_modifying_tool_output, dict):
        return None

    raw_tool_output = last_modifying_tool_output.get("output")
    normalized_output = (
        raw_tool_output.content
        if hasattr(raw_tool_output, "content")
        else raw_tool_output
    )
    if not isinstance(normalized_output, str):
        return None

    try:
        parsed = json.loads(normalized_output)
    except (TypeError, json.JSONDecodeError, ValueError):
        return None

    if parsed.get("status") != "success":
        return None

    tool_name = last_modifying_tool_output.get("tool_name")
    if tool_name == "reorder_report_columns":
        return "The report columns have been successfully reordered."
    return "The report has been successfully updated."


def _append_context_message(
    entries: List[Dict[str, str]],
    *,
    role: str,
    content: Optional[str],
) -> None:
    normalized = str(content or "").strip()
    if not normalized:
        return

    if role == "assistant" and _is_transient_assistant_message(normalized):
        if entries and entries[-1].get("role") == "user":
            entries.pop()
        return

    entries.append({"role": role, "content": normalized})


def _build_filtered_history_messages(history_models: List[Any]) -> List[Dict[str, str]]:
    messages: List[Dict[str, str]] = []
    for history_item in history_models or []:
        role = (
            "user"
            if getattr(history_item, "message_type", None) == "user"
            else "assistant"
        )
        _append_context_message(
            messages,
            role=role,
            content=getattr(history_item, "content", None),
        )
    return messages


def _get_last_meaningful_assistant_message(history_models: List[Any]) -> Optional[str]:
    fallback_content: Optional[str] = None
    for history_item in history_models or []:
        if getattr(history_item, "message_type", None) != "assistant":
            continue
        content = str(getattr(history_item, "content", "") or "").strip()
        if not content:
            continue
        if fallback_content is None:
            fallback_content = content
        if not _is_transient_assistant_message(content):
            return content
    return fallback_content


async def _persist_agent_terminal_message(
    *,
    db: AsyncSession,
    session_id: Optional[int],
    content: Optional[str],
) -> None:
    normalized = str(content or "").strip()
    if not session_id or not normalized:
        return

    try:
        db.add(
            ChatMessage(
                session_id=session_id,
                message_type="assistant",
                content=normalized,
            )
        )
        await db.commit()
    except Exception as exc:
        try:
            await db.rollback()
        except Exception:
            pass
        log_agent_debug(
            "FAILED TO PERSIST TERMINAL CHAT MESSAGE",
            {
                "session_id": session_id,
                "content_preview": normalized[:200],
                "error": str(exc),
            },
        )


def _log_stream_cancellation(
    *,
    stream_name: str,
    current_user: Optional[User] = None,
    connection: Optional[Connection] = None,
    session_id: Optional[int] = None,
    question: Optional[str] = None,
) -> None:
    payload = {
        "stream_name": stream_name,
        "user_id": getattr(current_user, "id", None),
        "connection_id": getattr(connection, "id", None),
        "session_id": session_id,
        "question": (question or "")[:300],
    }
    log_agent_debug("STREAM CANCELLED", payload)
    if connection is not None and is_remote_query_proxy_connection(connection):
        log_tres_stdout("Stream cancelled", payload)


def format_offset(offset_minutes: int) -> str:
    """
    Convert JavaScript-style offset minutes (Date.getTimezoneOffset)
    to human readable UTC offset string.
    """
    try:
        minutes = int(offset_minutes)
    except Exception:
        minutes = 0
    total = -minutes  # JS offset is minutes behind/ahead of UTC (negative for UTC+)
    sign = "+" if total >= 0 else "-"
    abs_total = abs(total)
    hours = abs_total // 60
    mins = abs_total % 60
    return f"UTC{sign}{hours:02d}:{mins:02d}"


def human_time_string(
    user_localtime_str: str, user_tz: str, offset_minutes: int
) -> str:
    """
    Produce a friendly, human-readable date and time string in the user's timezone.
    """
    # Parse the incoming timestamp (likely ISO-8601 UTC from frontend)
    try:
        dt = datetime.fromisoformat(user_localtime_str)
    except Exception:
        dt = datetime.now(timezone.utc)

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    target_dt = dt
    tz_label = user_tz or "local time"

    # Try the provided timezone first
    if user_tz:
        try:
            tzinfo = ZoneInfo(user_tz)
            target_dt = dt.astimezone(tzinfo)
        except Exception:
            # Fall back to offset minutes
            pass

    if target_dt is dt:  # no zone conversion happened
        try:
            delta = timedelta(minutes=-int(offset_minutes))
            tzinfo = timezone(delta)
            target_dt = dt.astimezone(tzinfo)
        except Exception:
            target_dt = dt

    # Build readable pieces
    date_str = f"{target_dt.strftime('%B')} {target_dt.day}, {target_dt.year}"
    time_str = target_dt.strftime("%I:%M %p").lstrip("0")
    offset_str = format_offset(offset_minutes)
    return f"Today is {date_str} and the time is {time_str} ({tz_label}, {offset_str})."


def _coerce_numeric(value: Any) -> Optional[float]:
    """Best-effort numeric parser that accepts ints/floats/decimals and numeric strings."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        try:
            return float(value)
        except Exception:
            return None
    if isinstance(value, str):
        cleaned = value.replace(",", "").strip()
        if not cleaned:
            return None
        try:
            return float(Decimal(cleaned))
        except (InvalidOperation, ValueError):
            return None
    return None


def _is_text_dimension(value: Any) -> bool:
    """True when the value looks like a non-empty, non-numeric string label."""
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if not stripped:
        return False
    if stripped.lower() in {"none", "null", "n/a", "na", "-"}:
        return False
    return _coerce_numeric(stripped) is None


def _humanize_col(col: str) -> str:
    return str(col).replace("_", " ").strip()


def _format_metric_number(value: Any) -> str:
    num = _coerce_numeric(value)
    if num is None:
        return str(value)
    if abs(num - round(num)) < 1e-9:
        return f"{int(round(num)):,}"
    return f"{num:,.2f}"


def _should_return_text_for_metric(
    question: str, chart_type: str, data: List[Dict[str, Any]]
) -> bool:
    """
    Convert to text answer only for "string-first" metric intents
    (e.g., "who is my top client"), while keeping numeric metrics as charts.
    """
    if chart_type != "metric" or not isinstance(data, list) or len(data) != 1:
        return False
    row = data[0]
    if not isinstance(row, dict) or not row:
        return False

    has_text_dimension = any(_is_text_dimension(v) for v in row.values())
    if not has_text_dimension:
        return False

    # Require at least one usable numeric metric so we don't narrate null rows.
    has_numeric_metric = any(_coerce_numeric(v) is not None for v in row.values())
    if not has_numeric_metric:
        return False

    q = (question or "").lower()
    entity_keywords = [
        "client",
        "customer",
        "vendor",
        "supplier",
        "brand",
        "product",
        "company",
    ]
    rank_keywords = [
        "top",
        "best",
        "highest",
        "lowest",
        "largest",
        "smallest",
        "leading",
    ]

    has_entity = any(keyword in q for keyword in entity_keywords)
    has_rank = any(keyword in q for keyword in rank_keywords)
    asks_who_or_which = ("who" in q) or ("which" in q)

    # Only convert when prompt is clearly asking for a ranked entity name.
    return has_entity and (has_rank or asks_who_or_which)


def _build_metric_text_answer(question: str, data: List[Dict[str, Any]]) -> str:
    row = data[0]
    text_cols = [(k, v) for k, v in row.items() if _is_text_dimension(v)]
    numeric_cols = [(k, v) for k, v in row.items() if _coerce_numeric(v) is not None]

    if text_cols:
        _, entity_value = text_cols[0]
    else:
        _, entity_value = next(iter(row.items()))

    q = (question or "").lower()
    if "client" in q:
        prefix = "Your top client"
    elif "customer" in q:
        prefix = "Your top customer"
    elif "vendor" in q or "supplier" in q:
        prefix = "Your top supplier"
    elif "brand" in q:
        prefix = "Your top brand"
    elif "product" in q:
        prefix = "Your top product"
    else:
        prefix = "The top result"

    if numeric_cols:
        metric_col, metric_value = numeric_cols[0]
        return (
            f"{prefix} is {entity_value} with "
            f"{_humanize_col(metric_col).lower()} of {_format_metric_number(metric_value)}."
        )
    return f"{prefix} is {entity_value}."


async def generate_filters_for_chart(
    columns: List[str],
    cleaned_data: List[Dict[str, Any]],
    sql_query: str,
) -> List[Dict[str, Any]]:
    """
    Inspects chart columns and sample data and returns a list of
    FilterDefinition objects suitable for rendering as UI filter chips.

    Each FilterDefinition:
      {
        "field":  str,           # exact column name from data
        "label":  str,           # human-readable label for the UI chip group
        "type":   "category" | "month" | "date_range" | "numeric_range",
        "values": list[str]      # distinct values (empty for range types)
      }

    Rules:
    - Only include columns that are genuinely useful for filtering
      (dates, categories, regions, status fields, etc.).
    - Skip high-cardinality ID or free-text columns.
    - For date/month columns, extract distinct month values as "Jan", "Feb", etc.
    - For numeric columns with <= 10 distinct values treat them as category;
      otherwise use type "numeric_range" with values=[].
    - Return at most 4 filter groups.
    - If no filterable columns exist, return [].
    """
    if not cleaned_data or not columns:
        return []

    # If the result is a single row with a single column, skip filter generation entirely.
    # Filters are only meaningful on charts with multiple rows and/or dimensional columns.
    if len(cleaned_data) <= 1 and len(columns) <= 1:
        return []

    prompt = f"""You are a BI assistant. Given chart columns and sample data, identify columns suitable for UI filter chips.

Columns: {json.dumps(columns)}
Sample data (first 20 rows): {json.dumps(cleaned_data[:20], default=str)}

Return ONLY a JSON array (no markdown). Each element:
{{
  "field": "<exact column name>",
  "label": "<human label, e.g. Month, Category, Region>",
  "type": "category" | "month" | "date_range" | "numeric_range",
  "values": ["val1", "val2", ...]
}}

Rules:
- Skip ID columns, free-text, or columns with > 50 distinct values.
- For date/timestamp columns extract distinct month abbreviations (Jan, Feb, ...).
- Return at most 4 filter groups.
- If nothing is filterable return []."""
    try:
        resp = await get_llm_lite().ainvoke(
            [
                {
                    "role": "system",
                    "content": "You output only valid JSON arrays. No markdown, no explanation.",
                },
                {"role": "user", "content": prompt},
            ]
        )
        raw = (
            (resp.content or "")
            .strip()
            .replace("```json", "")
            .replace("```", "")
            .strip()
        )
        filters = json.loads(raw)
        if isinstance(filters, list):
            # Filter out filters that have only one value available
            filtered_filters = []
            for filter_def in filters[:4]:
                if isinstance(filter_def, dict) and "values" in filter_def:
                    # Only include filter if it has multiple values or is a range type
                    if (
                        filter_def.get("type") in ["date_range", "numeric_range"]
                        or len(filter_def["values"]) > 1
                    ):
                        filtered_filters.append(filter_def)
                else:
                    filtered_filters.append(filter_def)
            return filtered_filters
    except Exception as filter_err:
        log_agent_debug("FILTER_GENERATION_FAILED", {"error": str(filter_err)})
    return []


@tool(args_schema=FinalSQLResponse)
def submit_final_sql_query(sql_query: str):
    """
    Call this tool ONLY when you have successfully generated the final SQL query.
    This acts as your final answer to the user.
    """
    # This function captures the AI's output.
    # It doesn't execute the SQL itself; the event loop will grab the arguments.
    return "SQL submitted successfully."


@tool(args_schema=TextResponse)
def submit_text_response(message: str):
    """
    Use this tool ONLY for genuine greetings (hi, hello, thanks), casual small talk,
    off-topic refusals, or hard technical blockers where all other tools have failed.
    ABSOLUTE PROHIBITION: NEVER call this tool to ask the user what data they want,
    to request clarification about a data query, or to prompt them for a business metric.
    If the user asked anything data-related — even vaguely — proceed to sql_db_list_tables.
    Use request_clarification (with options) only if the query would return WRONG data
    under any assumption. Never use this tool as a substitute for attempting the query.
    """
    return "Response submitted successfully."


_GREETING_CLASSIFIER_SYSTEM_PROMPT = """
You are an intent classifier for Ally, an intelligent BI assistant.
Classify the user's message into exactly one of three categories:

1. "conversational" — greetings, small talk, "who are you", "how are you"
2. "platform_help"  — questions about HOW TO USE the ProactiveAI platform itself
   (navigation, features, settings, how to connect a database, how to create a dashboard,
    how to set up alerts, what a feature does, where to find something in the UI,
    how does this work, how do I get started, etc.)
3. "data_query"     — requests to query, analyze, or visualize the user's actual business data

Use the recent conversation context to resolve short follow-ups like "why?", "how?",
"what about that?". If the context makes the intent clear, do NOT ask for more context.

Return minified JSON with a single key:
"intent": one of "conversational", "platform_help", or "data_query"

Examples:
"hi there"                    → {"intent":"conversational"}
"hello"                       → {"intent":"conversational"}
"how are you"                 → {"intent":"conversational"}
"how do I add a chart?"       → {"intent":"platform_help"}
"where is the alerts tab?"    → {"intent":"platform_help"}
"how does this work?"         → {"intent":"platform_help"}
"show me revenue by month"    → {"intent":"data_query"}
"what were total sales?"      → {"intent":"data_query"}
"top groups by enrollment"    → {"intent":"data_query"}
"revenue by region"           → {"intent":"data_query"}
"monthly active users"        → {"intent":"data_query"}

IMPORTANT: When uncertain between "data_query" and "conversational", always choose "data_query".
Only use "conversational" when the message contains NO data or business request component whatsoever.
"""

_GREETING_RESPONSE_SYSTEM_PROMPT = """
You are Ally, a friendly BI assistant. The user has sent a greeting or conversational message.

Generate a single warm, concise reply (one sentence).

Rules:
- Check the conversation history. If any previous assistant message already used a phrase,
  do NOT reuse it — pick a clearly different phrasing.
- Rotate naturally through styles like:
  "Hey! What can I help you with?",
  "Hi there — what's on your mind?",
  "Hello! How can I help you today?",
  "Hey there! What would you like to explore?",
  "Hi! Ready when you are — what do you need?",
  "Hello! What can I dig into for you?",
  "Hey — what are we looking at today?"
- Never ask two questions at once.
- Keep it brief and natural.

Return only the reply text — no JSON, no quotes, no extra formatting.
"""


async def _generate_greeting_response_ai_engine(
    prompt: str, conversation_context: str = ""
) -> str:
    """Generate a varied greeting reply via lite LLM at temperature=0.7."""
    try:
        response = await get_llm_lite().ainvoke(
            [
                {"role": "system", "content": _GREETING_RESPONSE_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": (
                        f"Recent conversation context (oldest to newest):\n"
                        f"{conversation_context or '[none]'}\n\n"
                        f"User said: {prompt}"
                    ),
                },
            ],
            temperature=0.7,
        )
        return (response.content or "").strip()
    except Exception:
        return "Hello! How can I help you today?"


async def classify_query_intent(
    prompt: str, conversation_context: str = ""
) -> tuple[str, str]:
    """
    Classifies the user's prompt into one of three intent classes.
    Returns (intent_class, fast_response_text).
    intent_class: "conversational" | "platform_help" | "data_query"
    fast_response_text: non-empty only for "conversational", else empty string.
    """
    try:
        classifier_input = f"""Latest user message:
{prompt}

Recent conversation context (oldest to newest):
{conversation_context or "[none]"}
"""

        response = await get_llm_lite().ainvoke(
            [
                {"role": "system", "content": _GREETING_CLASSIFIER_SYSTEM_PROMPT},
                {"role": "user", "content": classifier_input},
            ],
            temperature=0,
        )

        content = response.content.strip()
        if content.startswith("```json"):
            content = content[7:-3].strip()
        elif content.startswith("```"):
            content = content[3:-3].strip()

        result = json.loads(content)
        intent = result.get("intent", "data_query")
        if intent not in ("conversational", "platform_help", "data_query"):
            intent = "data_query"

        conv_response = ""
        if intent == "conversational":
            conv_response = await _generate_greeting_response_ai_engine(
                prompt, conversation_context
            )

        return intent, conv_response
    except Exception as e:
        log_error("Error in 3-class intent classification", e)
        return "data_query", ""


# ---------------------------------------------------------------------------
# Backwards-compatible shim — used by dashboard and report callers.
# ---------------------------------------------------------------------------
async def is_conversational_query(
    prompt: str, conversation_context: str = ""
) -> tuple[bool, str]:
    """
    Legacy 2-class wrapper around classify_query_intent.
    Dashboard and report callers use this until they are updated.
    """
    intent, response = await classify_query_intent(prompt, conversation_context)
    return intent == "conversational", response


async def _resolve_query_connection(
    *,
    db: AsyncSession,
    current_user: User,
    connection_id: Optional[int],
) -> Connection:
    proxy_connection = await resolve_user_tres_proxy_connection(db, current_user)
    if proxy_connection is not None:
        log_agent_debug(
            "AUTO RESOLVED TRES PROXY CONNECTION",
            {
                "user_id": current_user.id,
                "requested_connection_id": connection_id,
                "resolved_connection_id": proxy_connection.id,
            },
        )
        log_tres_stdout(
            "Auto resolved Tres proxy connection",
            {
                "user_id": current_user.id,
                "requested_connection_id": connection_id,
                "resolved_connection_id": proxy_connection.id,
            },
        )
        return proxy_connection

    if is_tres_proxy_user(current_user):
        log_tres_stdout(
            "Tres env user missing proxy-backed connection",
            {
                "user_id": getattr(current_user, "id", None),
                "requested_connection_id": connection_id,
            },
        )
        raise HTTPException(
            status_code=404,
            detail="TRES proxy connection is not configured for this user.",
        )

    connection: Optional[Connection] = None
    if connection_id is not None:
        result = await db.execute(
            select(Connection).where(Connection.id == connection_id)
        )
        connection = result.scalar_one_or_none()
        if connection is not None:
            permission = await calculate_connection_permission(
                current_user, connection, db
            )
            if not permission:
                raise HTTPException(status_code=403, detail="Access denied")
            return connection

    if connection_id is None:
        raise HTTPException(
            status_code=400, detail="connection_id is required for this user."
        )
    raise HTTPException(
        status_code=404, detail="The requested database connection could not be found."
    )


@router.post("/connections/query/stream", tags=["AI Agent"])
@router.post("/connections/{connection_id:int}/query/stream", tags=["AI Agent"])
async def execute_agent_query_stream(
    req_body: AgentQueryRequest,
    request: Request,
    connection_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    is_retry: bool = Query(
        False, description="Set to true to activate retry logic with extended context."
    ),
    sql_only: bool = Query(
        False,
        description="If true, generate only the SQL and do NOT execute it against the database.",
    ),
):
    """
    Executes a natural language query against a database, streaming the AI's thought process.
    The SQL query is included in the payload but NOT streamed/displayed to the user.
    """

    async def event_generator():
        """This async generator function produces the stream of events for the client."""
        nonlocal connection_id
        step_counter = 0
        final_sql_query = ""

        # LOG START
        log_agent_debug(
            "START AGENT QUERY",
            {
                "connection_id": connection_id,
                "question": req_body.question,
                "session_id": req_body.session_id,
                "is_retry": is_retry,
            },
        )

        # Time context from frontend headers (added by middleware)
        user_tz = getattr(request.state, "user_tz", "UTC")
        user_localtime = getattr(
            request.state, "user_localtime", datetime.now(timezone.utc).isoformat()
        )
        user_offset_minutes = getattr(request.state, "user_offset_minutes", 0)
        user_offset_str = format_offset(user_offset_minutes)
        user_time_context = (
            f"User local time: {user_localtime} ({user_tz}, {user_offset_str})"
        )

        try:
            # Quick direct handling: if user is asking for current time/date/timezone, answer immediately.
            lower_q = (req_body.question or "").lower()
            time_phrases = [
                "what is the time",
                "what's the time",
                "what time is it",
                "time now",
                "current time",
                "local time",
                "current date",
                "today's date",
                "what day is it",
                "what is today",
                "time zone",
                "timezone",
                "which timezone",
            ]
            if any(p in lower_q for p in time_phrases):
                step_counter += 1
                response_text = human_time_string(
                    user_localtime, user_tz, user_offset_minutes
                )
                await _persist_agent_terminal_message(
                    db=db,
                    session_id=req_body.session_id,
                    content=response_text,
                )
                quick_event = AgentStep(
                    step=step_counter,
                    message="Complete",
                    is_final=True,
                    step_type="final_answer",
                    response_type="conversational",
                    content=response_text,
                    payload={"response_type": "answer", "content": response_text},
                ).model_dump_json()
                yield f"data: {quick_event}\n\n"
                return

            step_counter += 1
            yield emit_thinking_event("intent_analyzer", "Analyzing your question...", "Understanding Query", "investigation", "brain")
            if await request.is_disconnected():
                _log_stream_cancellation(
                    stream_name="connections_query_stream",
                    current_user=current_user,
                    session_id=req_body.session_id,
                    question=req_body.question,
                )
                return

            connection: Optional[Connection] = None
            connection_resolution_error: Optional[HTTPException] = None
            connection_name = ""
            is_tresmaster_domain = False
            is_tres_env_user = is_tres_proxy_user(current_user)

            if connection_id is not None or is_tres_env_user:
                try:
                    connection = await _resolve_query_connection(
                        db=db,
                        current_user=current_user,
                        connection_id=connection_id,
                    )
                except HTTPException as exc:
                    connection_resolution_error = exc
                else:
                    connection_id = connection.id
                    connection_name = getattr(connection, "connection_name", "") or ""
                    is_tresmaster_domain = (
                        is_tres_env_user
                        and is_remote_query_proxy_connection(connection)
                    )

            # --- PLAYGROUND "ADD TO MEMORY" CACHE FAST-PATH ---
            # Try Redis L1 / Qdrant L2 lookup before any LLM calls. If a
            # curated training example matches, stream it directly and skip
            # the entire pipeline (classifier, planner, agent, executor).
            if connection is not None and (req_body.question or "").strip():
                try:
                    from services.query_memory_cache import try_serve_from_memory
                    cached_stream_gen = await try_serve_from_memory(
                        db=db,
                        user=current_user,
                        connection=connection,
                        query=(req_body.question or "").strip(),
                        db_session_id=req_body.session_id or 0,
                    )
                    if cached_stream_gen is not None:
                        async for chunk in cached_stream_gen:
                            yield chunk
                        return
                except Exception as _cache_err:
                    log_agent_debug(
                        "QCACHE CHECK FAILED", {"error": str(_cache_err)}
                    )

            # --- CONVERSATIONAL FAST-PATH ---
            classifier_context = ""
            if req_body.session_id:
                from services.chat_history_service import get_summarized_history

                _recent = await get_summarized_history(
                    session_id=req_body.session_id,
                    session_type="chat",
                    db=db,
                    max_tokens=500,
                    recent_turns_to_keep=6,
                )
                classifier_context = "\n".join(
                    f"{m.get('role', '')}: {m.get('content', '')}" for m in _recent
                )
            if not is_tresmaster_domain:
                intent, conv_response = await classify_query_intent(
                    req_body.question, conversation_context=classifier_context
                )

                if intent == "conversational" and conv_response:
                    # --- existing conversational fast-path ---
                    if req_body.session_id:
                        db.add(
                            ChatMessage(
                                session_id=req_body.session_id,
                                message_type="assistant",
                                content=conv_response,
                            )
                        )
                        await db.commit()
                    final_event = AgentStep(
                        step=step_counter + 1,
                        message="Complete",
                        is_final=True,
                        step_type="final_answer",
                        response_type="conversational",
                        content=conv_response,
                        payload={"response_type": "answer", "content": conv_response},
                    ).model_dump_json()
                    yield f"data: {final_event}\n\n"
                    return

                elif intent == "platform_help":
                    # --- NEW: platform help fast-path ---
                    from services.platform_help_service import (
                        get_platform_help_response,
                    )

                    yield emit_thinking_event("context_assembler", "Looking up platform guide...", "Platform Help", "investigation", "book-open")

                    platform_answer = await get_platform_help_response(
                        req_body.question, conversation_context=classifier_context
                    )
                    if req_body.session_id:
                        db.add(
                            ChatMessage(
                                session_id=req_body.session_id,
                                message_type="assistant",
                                content=platform_answer,
                            )
                        )
                        await db.commit()

                    final_event = AgentStep(
                        step=step_counter + 2,
                        message="Complete",
                        is_final=True,
                        step_type="final_answer",
                        response_type="platform_help",
                        content=platform_answer,
                        payload={"response_type": "answer", "content": platform_answer},
                    ).model_dump_json()
                    yield f"data: {final_event}\n\n"
                    return

                # else: "data_query" — falls through to the SQL agent below
            else:
                log_agent_debug(
                    "SKIPPING CONVERSATIONAL FAST-PATH FOR TRES",
                    {
                        "connection_id": connection_id,
                        "connection_name": connection_name,
                        "question": req_body.question,
                    },
                )
                log_tres_stdout(
                    "Skipping conversational fast-path for Tres",
                    {
                        "connection_id": connection_id,
                        "connection_name": connection_name,
                        "question": req_body.question,
                    },
                )
            # --------------------------------

            # STEP 1: SETUP & VALIDATION
            if connection is None:
                if connection_resolution_error is not None:
                    error_content = str(connection_resolution_error.detail)
                    if is_tres_env_user:
                        error_content = _tres_connection_failure_message(
                            connection_resolution_error
                        )
                        log_tres_stdout(
                            "Returning generic Tres connection error during connection resolution",
                            {
                                "user_id": getattr(current_user, "id", None),
                                "requested_connection_id": connection_id,
                                "error": str(connection_resolution_error.detail),
                            },
                        )
                    error_payload = AgentStep(
                        step=step_counter,
                        message="Complete",
                        is_final=True,
                        payload=_assistant_answer_payload(error_content),
                    ).model_dump_json()
                    await _persist_agent_terminal_message(
                        db=db,
                        session_id=req_body.session_id,
                        content=error_content,
                    )
                    yield f"data: {error_payload}\n\n"
                    return

                try:
                    connection = await _resolve_query_connection(
                        db=db,
                        current_user=current_user,
                        connection_id=connection_id,
                    )
                except HTTPException as exc:
                    error_content = str(exc.detail)
                    if is_tres_env_user:
                        error_content = _tres_connection_failure_message(exc)
                        log_tres_stdout(
                            "Returning generic Tres connection error after deferred connection resolution",
                            {
                                "user_id": getattr(current_user, "id", None),
                                "requested_connection_id": connection_id,
                                "error": str(exc.detail),
                            },
                        )
                    error_payload = AgentStep(
                        step=step_counter,
                        message="Complete",
                        is_final=True,
                        payload=_assistant_answer_payload(error_content),
                    ).model_dump_json()
                    await _persist_agent_terminal_message(
                        db=db,
                        session_id=req_body.session_id,
                        content=error_content,
                    )
                    yield f"data: {error_payload}\n\n"
                    return

                connection_id = connection.id
                connection_name = getattr(connection, "connection_name", "") or ""
                is_tresmaster_domain = (
                    is_tres_env_user and is_remote_query_proxy_connection(connection)
                )

            if connection.type.lower() not in [
                "postgresql",
                "mysql",
                "excel",
                "gsheet",
            ]:
                unsupported_connection_message = (
                    "I can only query PostgreSQL, MySQL, Excel, or Google Sheets data sources in this chat right now. "
                    "Please choose a supported connection and try again."
                )
                error_payload = AgentStep(
                    step=step_counter,
                    message="Complete",
                    is_final=True,
                    payload=_assistant_answer_payload(unsupported_connection_message),
                ).model_dump_json()
                await _persist_agent_terminal_message(
                    db=db,
                    session_id=req_body.session_id,
                    content=unsupported_connection_message,
                )
                yield f"data: {error_payload}\n\n"
                return
            connection_type = str(getattr(connection, "type", "") or "").lower()
            is_file_or_sheet_source = connection_type in {"excel", "gsheet"}
            is_proxy_connection = (
                is_remote_query_proxy_connection(connection)
                and not is_file_or_sheet_source
            )
            pool_info = None
            db_engine = None
            schema_to_use = getattr(connection, "schema_name", None)
            effective_schema = schema_to_use

            # --- TRESMASTER DOMAIN DETECTION ---
            # Tres mode is enabled for users listed in runtime TRES_PROXY_USER_IDS when
            # their resolved connection is proxy-backed. This avoids relying on
            # a specific connection name and supports multiple runtime-listed users.

            is_shopify_connection = (
                not is_proxy_connection
                and connection.type.lower() == "postgresql"
                and bool(schema_to_use)
                and connection_name.lower().startswith("shopify -")
            )
            log_agent_debug(
                f"connection id={connection.id} name={connection_name} "
                f"type={connection.type.lower()} schema_name={schema_to_use} "
                f"is_shopify={is_shopify_connection} is_tresmaster={is_tresmaster_domain} "
                f"is_proxy={is_proxy_connection}"
            )
            include_tables: list[str] | None = None
            langchain_db = None
            proxy_tables: List[Dict[str, Any]] = []
            file_tables: List[Dict[str, Any]] = []

            if connection.type.lower() in {"excel", "gsheet"}:
                try:
                    metadata_bundle = await ensure_connection_table_metadata(
                        db,
                        user=current_user,
                        connection=connection,
                    )
                    file_tables = metadata_bundle.get("tables", [])
                    if not file_tables:
                        raise ValueError(
                            "No detected tables are available for this file source yet."
                        )
                    available_table_names = [
                        str(entry.get("table_name"))
                        for entry in file_tables
                        if entry.get("table_name")
                    ]
                    include_tables = await ensure_effective_table_names(
                        db,
                        user=current_user,
                        connection=connection,
                        available_table_names=available_table_names,
                    )
                    filtered_file_tables = [
                        entry
                        for entry in file_tables
                        if entry.get("table_name") in include_tables
                    ]
                    langchain_db = SchemaOnlyDatabaseAdapter(
                        dialect="duckdb",
                        tables=filtered_file_tables or file_tables,
                    )
                except Exception as source_schema_error:
                    source_error_message = f"Unable to read schema from this {connection.type} source: {source_schema_error}"
                    error_payload = AgentStep(
                        step=step_counter,
                        message="Complete",
                        is_final=True,
                        payload=_assistant_answer_payload(source_error_message),
                    ).model_dump_json()
                    await _persist_agent_terminal_message(
                        db=db,
                        session_id=req_body.session_id,
                        content=source_error_message,
                    )
                    yield f"data: {error_payload}\n\n"
                    return
            elif is_proxy_connection:
                proxy_metadata_started = time.perf_counter()
                metadata_bundle = await ensure_connection_table_metadata(
                    db,
                    user=current_user,
                    connection=connection,
                )
                proxy_metadata_ms = int(
                    (time.perf_counter() - proxy_metadata_started) * 1000
                )
                proxy_tables = metadata_bundle.get("tables", [])
                metadata_status = metadata_bundle.get("metadata_status")
                cache_status = metadata_bundle.get("cache_status")
                sample_tables = [
                    str(entry.get("table_name"))
                    for entry in proxy_tables[:5]
                    if entry.get("table_name")
                ]
                print(
                    f"[TRES_PROXY] AI agent using proxy-backed schema metadata "
                    f"connection_id={connection.id} user_id={current_user.id} "
                    f"tables={len(proxy_tables)} status={metadata_status}"
                )
                log_tres_stdout(
                    "Loaded Tres proxy schema metadata",
                    {
                        "connection_id": connection.id,
                        "user_id": current_user.id,
                        "metadata_status": metadata_status,
                        "cache_status": cache_status,
                        "metadata_fetch_ms": proxy_metadata_ms,
                        "table_count": len(proxy_tables),
                        "sample_tables": sample_tables,
                    },
                )
                if not proxy_tables:
                    log_tres_stdout(
                        "Returning generic Tres connection error because schema metadata is unavailable",
                        {
                            "connection_id": connection.id,
                            "user_id": current_user.id,
                            "metadata_status": metadata_status,
                        },
                    )
                    error_payload = AgentStep(
                        step=step_counter,
                        message="Complete",
                        is_final=True,
                        payload=_assistant_answer_payload(
                            _tres_connection_failure_message()
                        ),
                    ).model_dump_json()
                    await _persist_agent_terminal_message(
                        db=db,
                        session_id=req_body.session_id,
                        content=_tres_connection_failure_message(),
                    )
                    yield f"data: {error_payload}\n\n"
                    return
                langchain_db = SchemaOnlyDatabaseAdapter(
                    dialect="mysql", tables=proxy_tables
                )
            else:
                if connection_id not in connection_pool.pools:
                    connection_details = {
                        "type": connection.type,
                        "host": connection.host,
                        "port": connection.port,
                        "database": connection.database,
                        "username": connection.username,
                        "encrypted_password": connection.encrypted_password,
                    }

                    established = await connection_pool.establish_connection(
                        connection_id, connection_details
                    )
                    if not established:
                        connection_failure_message = (
                            _friendly_connection_issue_message()
                        )
                        error_payload = AgentStep(
                            step=step_counter,
                            message="Complete",
                            is_final=True,
                            payload=_assistant_answer_payload(
                                connection_failure_message
                            ),
                        ).model_dump_json()
                        await _persist_agent_terminal_message(
                            db=db,
                            session_id=req_body.session_id,
                            content=connection_failure_message,
                        )
                        yield f"data: {error_payload}\n\n"
                        return

                pool_info = connection_pool.pools.get(connection_id)
                if not pool_info:
                    connection_failure_message = _friendly_connection_issue_message()
                    error_payload = AgentStep(
                        step=step_counter,
                        message="Complete",
                        is_final=True,
                        payload=_assistant_answer_payload(connection_failure_message),
                    ).model_dump_json()
                    await _persist_agent_terminal_message(
                        db=db,
                        session_id=req_body.session_id,
                        content=connection_failure_message,
                    )
                    yield f"data: {error_payload}\n\n"
                    return

                db_engine = pool_info["pool"]
                if is_shopify_connection:
                    shopify_tables, resolved_schema = await get_shopify_allowed_tables(
                        connection, pool_info
                    )
                    if resolved_schema:
                        effective_schema = resolved_schema
                    if not shopify_tables:
                        schema_label = resolved_schema or schema_to_use or "unknown"
                        shopify_error_content = f"No dim_/fct_ tables found under schema '{schema_label}'. Try syncing Shopify again."
                        error_payload = AgentStep(
                            step=step_counter,
                            message="Complete",
                            is_final=True,
                            payload=_assistant_answer_payload(shopify_error_content),
                        ).model_dump_json()
                        await _persist_agent_terminal_message(
                            db=db,
                            session_id=req_body.session_id,
                            content=shopify_error_content,
                        )
                        yield f"data: {error_payload}\n\n"
                        return
                    include_tables = shopify_tables
                    log_agent_debug(
                        f"Shopify connection: restricting to schema '{effective_schema}' tables: "
                        f"{', '.join(shopify_tables)}"
                    )

            # Use cached table names to bypass introspection
            try:
                table_lookup_db = langchain_db
                if not is_proxy_connection and table_lookup_db is None:
                    if effective_schema and connection.type.lower() == "postgresql":
                        table_lookup_db = await asyncio.to_thread(
                            SQLDatabase,
                            engine=db_engine,
                            schema=effective_schema,
                            lazy_table_reflection=True,
                            view_support=True,
                        )
                    else:
                        lookup_schema = (
                            "public"
                            if connection.type.lower() == "postgresql"
                            else None
                        )
                        table_lookup_db = await asyncio.to_thread(
                            SQLDatabase,
                            engine=db_engine,
                            schema=lookup_schema,
                            lazy_table_reflection=True,
                            view_support=True,
                        )

                cached_table_names = await get_cached_table_names(
                    connection.id,
                    table_lookup_db,
                    user_id=current_user.id,
                )
                if cached_table_names:
                    cached_table_names = await ensure_effective_table_names(
                        db,
                        user=current_user,
                        connection=connection,
                        available_table_names=cached_table_names,
                    )
                    cached_table_names = await _sanitize_table_names_for_sql_db(
                        table_names=cached_table_names,
                        sql_db=table_lookup_db,
                        context_label="MAIN_CHAT_INIT",
                        connection_id=connection.id,
                        user_id=current_user.id,
                    )
                    include_tables = include_tables or cached_table_names
            except Exception as e:
                log_agent_debug(f"Failed to load cached table names during init: {e}")

            if is_proxy_connection and include_tables:
                filtered_proxy_tables = [
                    entry
                    for entry in proxy_tables
                    if entry.get("table_name") in include_tables
                ]
                log_tres_stdout(
                    "Using Tres proxy tables in main chat",
                    {
                        "connection_id": connection.id,
                        "available_table_count": len(proxy_tables),
                        "effective_table_count": len(include_tables),
                        "sample_tables": include_tables[:10],
                    },
                )
                langchain_db = SchemaOnlyDatabaseAdapter(
                    dialect="mysql",
                    tables=filtered_proxy_tables or proxy_tables,
                )

            if not is_proxy_connection and connection.type.lower() not in {
                "excel",
                "gsheet",
            }:
                schema_for_builder = None
                if connection.type.lower() == "postgresql":
                    if effective_schema:
                        log_agent_debug(
                            "AI AGENT SCHEMA",
                            {
                                "schema": effective_schema,
                                "connection_id": connection.id,
                            },
                        )
                        schema_for_builder = effective_schema
                    else:
                        effective_schema = "public"
                        schema_for_builder = effective_schema

                (
                    langchain_db,
                    pool_error,
                ) = await ensure_connection_pool_and_langchain_db(
                    connection,
                    schema_to_use=schema_for_builder,
                    include_tables=include_tables,
                    lazy_table_reflection=True,
                )
                if pool_error:
                    error_payload = AgentStep(
                        step=step_counter,
                        message="Complete",
                        is_final=True,
                        payload=_assistant_answer_payload(pool_error),
                    ).model_dump_json()
                    await _persist_agent_terminal_message(
                        db=db,
                        session_id=req_body.session_id,
                        content=pool_error,
                    )
                    yield f"data: {error_payload}\n\n"
                    return
                if include_tables:
                    include_tables = await _sanitize_table_names_for_sql_db(
                        table_names=include_tables,
                        sql_db=langchain_db,
                        context_label="MAIN_CHAT_INIT",
                        connection_id=connection.id,
                        user_id=current_user.id,
                    )

            # RETRY LOGIC INJECTION
            retry_context = ""
            if is_retry and req_body.session_id:
                result = await db.execute(
                    select(ChatMessage)
                    .where(
                        ChatMessage.session_id == req_body.session_id,
                        ChatMessage.message_type == "assistant",
                    )
                    .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
                )
                last_ai_sql = "an unknown query"
                for prior_message in result.scalars().all():
                    if _looks_like_sql_message(prior_message.content):
                        last_ai_sql = prior_message.content
                        break

                retry_context = f"""
                **IMPORTANT RETRY INSTRUCTION:**
                The user has indicated that the previous attempt to answer this question failed or produced an incorrect result. The last generated query was: `{last_ai_sql}`.
                You MUST re-evaluate the user's request and the database schema carefully. Do NOT repeat the previous query. You must try an alternative approach by considering different tables, columns, or joins to generate a correct query.
                """

            dialect = langchain_db.dialect.lower()
            dialect_specific_rules = ""

            if dialect == "postgresql":
                logging.debug(
                    "Detected PostgreSQL dialect. Applying PostgreSQL-specific rules for agent."
                )
                dialect_specific_rules = """
                    1. **MANDATORY QUOTING**: This is a case-sensitive PostgreSQL database. You MUST enclose every table and column name in double quotes (`"`).
                    **Example**: `SELECT "ProductID", "finalPrice" FROM "faba_order_orders"`

                    2. **CASE-INSENSITIVE TEXT SEARCH**: When filtering on a single text value (like a status or name), you MUST use the `ILIKE` operator for case-insensitive matching.
                    **Example**: `WHERE "status" ILIKE 'cancelled'`

                    3. **FILTERING BY MULTIPLE VALUES**: If the user's query provides a list of text values for a single column (e.g., "statuses Completed, Pending, and Cancelled"), you MUST use the `IN` clause combined with the `LOWER()` function.
                    **Example**: `WHERE LOWER("status") IN ('completed', 'pending', 'cancelled')`

                    4. **DATE/TIME CASTING**: All date and timestamp columns like `"createdAt"` or `"updatedAt"` are stored as TEXT. You MUST explicitly cast them to a `timestamp` or `date` for comparisons.
                    **Example (Timestamp)**: `WHERE "createdAt"::timestamp >= NOW() - INTERVAL '30 days'`
                    **Example (Date)**: `WHERE "createdAt"::date = CURRENT_DATE`

                    5. **JSON ARRAY HANDLING**: When querying inside a `JSONB` array (e.g., an `items` column), you MUST use a `LATERAL` join to un-nest the array in the `FROM` clause. Do not add a comma before `LATERAL`.
                    **Correct Example**: `FROM "faba_order_orders" AS o, LATERAL jsonb_array_elements(o."items") AS item_data`

                    6. **TIME EXTRACTION**: To extract only the time from a TEXT column containing a full timestamp, you MUST use a two-step cast: `::timestamp::time`. A direct cast to `::time` will fail.
                    **Example**: `SELECT "createdAt"::timestamp::time FROM "some_table"`

                    7. **JOIN COLUMN QUALIFICATION**: When writing a query with a JOIN, you MUST always prefix every column reference with its table alias. Never use a bare column name if more than one table is involved, as it will cause an AmbiguousColumn error.
                    **Bad**: `WHERE "createdAt"::date >= '2025-01-01'`
                    **Good**: `WHERE o."createdAt"::date >= '2025-01-01'`
                    **Good**: `SELECT o."createdAt"::date AS "Date", u."firstName" FROM "orders" AS o JOIN "users" AS u ON o."userId" = u."id"`

                    8. **COMPUTED COLUMN ALIASING**: Every computed expression in SELECT (CASE WHEN, CONCAT, COALESCE, NULLIF, arithmetic, casts) MUST have a short snake_case alias using AS. Never leave a computed expression unaliased.
                    **Bad**: `SELECT CASE WHEN "status" = 1 THEN 'Active' ELSE 'Inactive' END FROM "contacts"`
                    **Good**: `SELECT CASE WHEN "status" = 1 THEN 'Active' ELSE 'Inactive' END AS contact_status FROM "contacts"`

                    9. **BOOLEAN COLUMNS**: PostgreSQL does NOT support comparing boolean columns with integers (`= 0` or `= 1`). Always use `true`/`false` literals.
                    **Bad**: `WHERE "isDeleted" = 0`  or  `WHERE "isDeleted" = 1`
                    **Good**: `WHERE "isDeleted" = false`  or  `WHERE "isDeleted" = true`
                    **Soft-delete pattern**: `WHERE ("isDeleted" IS NULL OR "isDeleted" = false)`
                """
            elif dialect == "mysql":
                logging.debug(
                    "Detected MySQL dialect. Applying MySQL-specific rules for agent."
                )
                dialect_specific_rules = """
                    1. **MANDATORY QUOTING**: This is a MySQL database. You MUST enclose every table and column name in backticks (`` ` ``). This is critical for correctness.
                    **Example**: `SELECT `ProductID` FROM `OrderDetails``

                    2. **CASE-INSENSITIVE TEXT SEARCH**: When filtering on a single text value, you MUST use the `LOWER()` function on both the column and the value.
                    **Example**: `WHERE LOWER(`status`) = LOWER('cancelled')`

                    3. **FILTERING BY MULTIPLE VALUES**: If the user's query provides a list of text values for a single column (e.g., "statuses Completed, Pending, and Cancelled"), you MUST use the `IN` clause combined with the `LOWER()` function.
                    **Example**: `WHERE LOWER(`status`) IN ('completed', 'pending', 'cancelled')`

                    4. **JOIN COLUMN QUALIFICATION**: When writing a query with a JOIN, you MUST always prefix every column reference with its table alias. Never use a bare column name if more than one table is involved, as it will cause an AmbiguousColumn error.
                    **Bad**: `WHERE `createdAt` >= '2025-01-01'`
                    **Good**: `WHERE o.`createdAt` >= '2025-01-01'`
                    **Good**: `SELECT o.`createdAt` AS `Date`, u.`firstName` FROM `orders` AS o JOIN `users` AS u ON o.`userId` = u.`id``

                    5. **COMPUTED COLUMN ALIASING**: Every computed expression in SELECT (CASE WHEN, CONCAT, CONCAT_WS, COALESCE, NULLIF, IF, IFNULL, arithmetic) MUST have a short snake_case alias using AS. Never leave a computed expression unaliased.
                    **Bad**: `SELECT CASE WHEN `status` = 1 THEN 'Active' ELSE 'Inactive' END FROM `contacts``
                    **Good**: `SELECT CASE WHEN `status` = 1 THEN 'Active' ELSE 'Inactive' END AS contact_status FROM `contacts``
                """
            else:
                logging.debug(
                    f"Detected a generic '{dialect}' dialect. Applying general rules for agent."
                )
                dialect_specific_rules = f"""
                    1. **CORRECT QUOTING**: Ensure all table and column names are quoted correctly for the '{dialect}' dialect, especially if they contain spaces or are reserved keywords.
                """

            # FEEDBACK RULES + APPROVED TRAINING INJECTION
            feedback_rules_context = ""
            approved_training_context = ""
            try:
                feedback_fetch_started = time.perf_counter()
                feedback_rules = await asyncio.wait_for(
                    get_relevant_rules(
                        query=req_body.question,
                        company_id=current_user.company_id or "",
                        connection_id=connection_id,
                        db=db,
                    ),
                    timeout=8.0,
                )
                feedback_fetch_ms = int(
                    (time.perf_counter() - feedback_fetch_started) * 1000
                )
                if feedback_rules:
                    rules_list = "\n".join(
                        f"  {i + 1}. {r}" for i, r in enumerate(feedback_rules)
                    )
                    feedback_rules_context = f"""
            SQL QUERY CORRECTION RULES (apply these to SQL formulation, column choices, joins, and filters ONLY — these rules do NOT affect whether to query the database or ask for clarification):
            {rules_list}
            """
                    log_agent_debug(
                        f"FEEDBACK RULES INJECTED ({len(feedback_rules)} rules)",
                        {"rules": feedback_rules, "fetch_ms": feedback_fetch_ms},
                    )
                else:
                    log_agent_debug(
                        "FEEDBACK RULES: No relevant rules found",
                        {
                            "company_id": current_user.company_id or "",
                            "connection_id": connection_id,
                            "query": req_body.question,
                            "fetch_ms": feedback_fetch_ms,
                        },
                    )
            except asyncio.TimeoutError:
                log_agent_debug(
                    "FEEDBACK RULES TIMEOUT",
                    {
                        "company_id": current_user.company_id or "",
                        "connection_id": connection_id,
                        "query": req_body.question,
                        "timeout_seconds": 8.0,
                    },
                )
            except Exception as e:
                log_agent_debug(
                    "FEEDBACK RULES ERROR",
                    {"error": str(e), "traceback": traceback.format_exc()},
                )

            # Merge context rules from knowledge_base_{company} (Add-to-Memory rules)
            try:
                from services.vector_db import search_context_rules as _search_ctx
                print(f"[MAIN-CHAT] Fetching context rules: company={current_user.company_id} connection={connection_id} query={req_body.question[:80]}")
                _ctx_rules = await asyncio.wait_for(
                    asyncio.to_thread(
                        _search_ctx,
                        req_body.question,
                        current_user.company_id or "",
                        connection_id,
                        5,
                        0.5,
                    ),
                    timeout=6.0,
                )
                print(f"[MAIN-CHAT] Context rules found: {len(_ctx_rules)}")
                if _ctx_rules:
                    feedback_rules = list(feedback_rules) + _ctx_rules if feedback_rules else _ctx_rules
                    rules_list = "\n".join(f"  {i + 1}. {r}" for i, r in enumerate(feedback_rules))
                    feedback_rules_context = f"""
            SQL QUERY CORRECTION RULES (apply these to SQL formulation, column choices, joins, and filters ONLY — these rules do NOT affect whether to query the database or ask for clarification):
            {rules_list}
            """
                    log_agent_debug(
                        f"CONTEXT KB RULES INJECTED ({len(_ctx_rules)} rules from knowledge_base_{current_user.company_id})",
                        {"ctx_rules": _ctx_rules},
                    )
            except Exception as _ctx_err:
                print(f"[MAIN-CHAT] Context rules ERROR: {_ctx_err}")
                log_agent_debug("CONTEXT KB RULES ERROR", {"error": str(_ctx_err)})

            try:
                approved_examples = await asyncio.wait_for(
                    get_relevant_admin_query_examples(
                        db=db,
                        company_id=current_user.company_id or "",
                        connection_id=connection_id,
                        query=req_body.question,
                    ),
                    timeout=2.0,
                )
                if approved_examples:
                    approved_training_context = format_admin_query_examples_context(
                        approved_examples
                    )
                    log_agent_debug(
                        f"APPROVED TRAINING EXAMPLES INJECTED ({len(approved_examples)} examples)",
                        {
                            "questions": [
                                example.question for example in approved_examples
                            ]
                        },
                    )
            except asyncio.TimeoutError:
                log_agent_debug(
                    "APPROVED TRAINING EXAMPLES TIMEOUT",
                    {
                        "company_id": current_user.company_id or "",
                        "connection_id": connection_id,
                        "query": req_body.question,
                        "timeout_seconds": 2.0,
                    },
                )
            except Exception as e:
                log_agent_debug(
                    "APPROVED TRAINING EXAMPLES ERROR",
                    {
                        "error": str(e),
                        "traceback": traceback.format_exc(),
                    },
                )

            combined_training_guidance = "\n".join(
                block
                for block in [feedback_rules_context, approved_training_context]
                if block
            )
            playground_kb_context = format_playground_kb_context(
                context_kb=list(req_body.context_kb or []),
                database_kb=list(req_body.database_kb or []),
                context_kb_files=list(req_body.context_kb_files or []),
                database_kb_files=list(req_body.database_kb_files or []),
                associated_outputs=req_body.associated_outputs,
            )

            # 2. Construct the system prompt for the ReAct agent.
            company_context_block = await _get_combined_prompt_context_block(
                db, current_user, req_body.question
            )
            deprecated_tables = await _resolve_deprecated_tables_from_company_context(
                db,
                company_code=current_user.company_id,
                user_id=current_user.id,
                query_text=req_body.question,
                preloaded_company_context_block=company_context_block,
            )
            sql_prompt_guardrails = get_sql_prompt_guardrails_block(deprecated_tables)
            if is_tresmaster_domain:
                system_prompt = get_tresmaster_system_prompt(
                    dialect=dialect,
                    dialect_specific_rules=dialect_specific_rules,
                    retry_context=retry_context,
                    additional_context="\n\n".join(
                        block
                        for block in [playground_kb_context, company_context_block]
                        if block
                    ),
                    feedback_rules_context=combined_training_guidance,
                )
            else:
                system_prompt = f"""You are a specialized Business Intelligence (BI) and Data Analysis Expert.

            **SCOPE OF CONVERSATION:**
            1. **BI Queries**: You MUST answer questions related to database data, sales, trends, customers, products, and general business metrics.
            2. **Greetings**: You may respond to friendly greetings (e.g., "hello", "hi") and gratitude (e.g., "thanks").
            3. **Off-Topic Queries**: For ANY request unrelated to BI, data analysis, or this dashboard (e.g., coding, cooking, general knowledge, creative writing), you MUST politely decline.
               - **Example Refusal**: "I'm sorry, I am a specialized BI assistant. I can only help you with data-related queries and business insights."

            {retry_context}

            {combined_training_guidance}
            {playground_kb_context}
            {company_context_block}

            **YOUR MANDATORY REASONING PROCESS:**
            1. **INTENT CHECK**: Determine if the message is a greeting, casual conversation, or off-topic. If so, call `submit_text_response` with a brief reply and STOP.
            2. **SEMANTIC TRANSLATION**: Analyze the `COMPANY DOCUMENT CONTEXT` to translate the user's conversational business terms (e.g., "Project Coordinator", "Brand Advisor") into their exact schema equivalents (e.g., specific column names, foreign keys, or IDs).
            3. **TABLE DISCOVERY**: Call `sql_db_list_tables` **EXACTLY ONCE** to identify the available table surface. For large databases, this tool may return a compact overview instead of every name.
            4. **LARGE DB SHORTLISTING**: If the database is large or the `sql_db_list_tables` result is summarized, call `sql_db_find_tables` with the most important business terms/entities to narrow the shortlist before schema inspection.
            5. **SCHEMA VERIFICATION**: Call `sql_db_schema` on only the most likely tables (prefer 3-8 tables, hard cap 8) to verify column names and join paths. If a translated column acts as a foreign key or category, you MUST also check logical auxiliary tables (e.g., `roles`, `status`, `users`, `categories`) before concluding data does not exist.
            6. **QUERY FORMULATION**: Formulate the query using the Dialect Rules below.
            7. **CLARIFICATION**: If the request is ambiguous, call `request_clarification` with:
               - A plain-English business question (no table/column names, no SQL terms).
               - 2–4 concrete `options` the user can tap to choose their intent.
               Example: question="What would you like to see broken down by?", options=["Product category", "Sales region", "Month", "Sales rep"]
            8. **EXECUTION**: Call the `submit_final_sql_query` tool to return your result.

            DIALECT RULES:
            {dialect_specific_rules}

            CONSTRAINTS:
            - Use `NULLIF` for division to prevent errors.
            - Use `SELECT DISTINCT` for lists.
            - Unless the user explicitly asks for all rows/full table output, every query must include `LIMIT 100`.
            - Do NOT use `SELECT *`; always select only required columns. Use `SELECT *` only if the user explicitly asks for all columns/full table output.
            - Do NOT repeat the same tool with the same input.
            - You may call `sql_db_find_tables` up to two times with different search terms on large databases.
            - If a tool call fails OR you feel tempted to call the same tool again with the same input, STOP and call `submit_text_response` with a brief blocker message.
            - NEVER use the words 'sample data', 'given data', 'provided data', or 'the data shows' in any response. Present all findings as authoritative knowledge of the user's actual business data.
            """  # end of base system prompt

            # THOUGHT VERBALIZATION: before each tool call the agent emits one
            # specific sentence naming the tables / metrics / join paths it will
            # use.  Those tokens stream via on_chat_model_stream and are emitted
            # as {"type": "token", "content": "..."} events (nlsql.agent_core format).
            system_prompt += """

REASONING TRANSPARENCY:
Before calling any tool, write ONE concise sentence (≤ 20 words) describing exactly what you are about to do.
Name the specific tables, columns, or metrics involved — never use vague filler like "Let me" or "I will now".
Examples:
- "Scanning available tables to locate revenue and region fields."
- "Reading schema for proposals and contacts to confirm join columns."
- "Building a JOIN across sales_2026_q1 and global_tax_records filtered to Q1 2026."
Do not repeat thoughts. Do not explain SQL syntax."""
            system_prompt += f"\n{sql_prompt_guardrails}\n"

            # Inject frontend-provided schema context (table descriptions, semantic layer status)
            if req_body.schema_context:
                schema_ctx = req_body.schema_context
                if schema_ctx.table_descriptions:
                    desc_lines = "\n".join(
                        f"  - `{tbl}`: {desc}"
                        for tbl, desc in schema_ctx.table_descriptions.items()
                        if desc
                    )
                    if desc_lines:
                        system_prompt += f"""
TABLE DESCRIPTIONS (user-provided context for each table):
{desc_lines}
Use these descriptions to understand what each table contains and choose the correct tables for the query.
"""
                if not schema_ctx.semantic_layer_built:
                    system_prompt += """
NOTE: The semantic layer has NOT been built for this connection. Table descriptions may be incomplete.
Be extra careful when interpreting column meanings — verify via schema inspection before assuming.
"""

            # Append time awareness context for the agent (applies to all domains)
            system_prompt += f"""
CURRENT USER TIME CONTEXT:
- {user_time_context}

TIME CALCULATION RULES — MANDATORY (derive all date ranges from the user local time above):

Always extract the current year, month, and day from the user local time before writing any date filter.
Never hardcode years or dates. Never ask the user to supply a date range for relative terms.

Quarter boundaries:
  Q1 = Jan 1 – Mar 31
  Q2 = Apr 1 – Jun 30
  Q3 = Jul 1 – Sep 30
  Q4 = Oct 1 – Dec 31

Relative period mapping (compute dynamically from current date):
  "this month"      → first day of current month  to  today
  "last month"      → first day of previous month  to  last day of previous month
  "this quarter"    → first day of current quarter  to  today
  "last quarter"    → first day of previous quarter  to  last day of previous quarter
  "this year" / "YTD" → Jan 1 of current year  to  today
  "last year"       → Jan 1 to Dec 31 of previous year
  "last N months"   → date exactly N months before today  to  today
  "last N days"     → date exactly N days before today  to  today

SQL pattern to use (use the dialect-appropriate date function):
  -- MySQL / last quarter example (if today is 2026-04-10, last quarter = Q1 2026 = Jan–Mar 2026):
  WHERE order_date >= '2026-01-01' AND order_date < '2026-04-01'

  -- PostgreSQL equivalent:
  WHERE order_date >= DATE_TRUNC('quarter', CURRENT_DATE - INTERVAL '3 months')
    AND order_date <  DATE_TRUNC('quarter', CURRENT_DATE)

Always prefer explicit date literals computed from the current date over relative SQL functions
when the dialect does not guarantee them (e.g. DuckDB, SQLite). For MySQL and PostgreSQL you
may use DATE_TRUNC, DATE_SUB, or INTERVAL as appropriate.

=== FINAL AUTHORITY — OVERRIDES ALL PRIOR INSTRUCTIONS INCLUDING FEEDBACK RULES AND COMPANY PERSONAS ===

RULE 1 — ALWAYS FOLLOW THROUGH THE FULL QUERY PIPELINE:
For any data-related message, follow these steps in order — NEVER short-circuit to asking the user:
  Step A: Call sql_db_list_tables.
  Step B: After receiving results, call sql_db_find_tables or sql_db_schema NEXT.
          NEVER call submit_text_response or request_clarification after sql_db_list_tables.
  Step C: If the database is large (>50 tables in the result), call sql_db_find_tables with
          the key business terms from the user's question to narrow the table list.
          Do NOT ask the user to clarify — extract the terms yourself and search.
  Step D: Call sql_db_schema on the most likely 1-5 tables.
  Step E: After calling sql_db_schema, you MUST write and submit SQL immediately.
          NEVER call submit_text_response or request_clarification after sql_db_schema.
          Once you have schema information you have enough context — write your best query and submit it.

RULE 2 — NEITHER submit_text_response NOR request_clarification ARE PERMITTED AFTER ANY TOOL CALL:
After calling ANY of sql_db_list_tables / sql_db_find_tables / sql_db_schema:
- You MUST proceed to the next pipeline step or submit SQL.
- Calling submit_text_response or request_clarification at this point is a CRITICAL ERROR.
- The pipeline ends ONLY at submit_final_sql_query or submit_text_response for greetings/blockers.

RULE 3 — request_clarification IS BANNED FOR SCHEMA-VISIBLE QUERIES:
If you have already called sql_db_schema and can see the table columns, you have enough
information to write a query. NEVER call request_clarification at this point.
request_clarification is only permitted BEFORE any schema inspection, and only when the
business entity in the question cannot be inferred from the table list at all.

RULE 4 — REASONABLE ASSUMPTIONS (make these and query without asking):
- "total products" / "number of products" → find a products/items/inventory table, COUNT(*)
- "sales by month" → find orders/sales/transactions table, SUM grouped by month
- "top customers" → find customers/clients table joined with orders, rank by total value
- "refunds" → find orders/transactions with refund/return/cancelled status
- "orders by year" → find orders table, COUNT grouped by year
- If no exact table name match: use sql_db_find_tables with the business noun, then proceed.
=== END FINAL AUTHORITY ===
"""

            agent_input_messages = []

            # Handle session & history with intelligent summarization
            if req_body.session_id:
                # Use summarization service to get optimized conversation history
                from services.chat_history_service import get_summarized_history

                summarized_messages = await get_summarized_history(
                    session_id=req_body.session_id,
                    session_type="chat",
                    db=db,
                    max_tokens=2000,
                    recent_turns_to_keep=5,
                )

                # Add summarized history to agent input
                for msg in summarized_messages:
                    _append_context_message(
                        agent_input_messages,
                        role=msg.get("role", "user"),
                        content=msg.get("content", ""),
                    )

            elif req_body.conversation_history:
                # Fallback: use frontend-provided conversation history when DB history unavailable
                for msg in req_body.conversation_history[-20:]:
                    _append_context_message(
                        agent_input_messages,
                        role=msg.role,
                        content=msg.content,
                    )
                log_agent_debug(
                    "USING FRONTEND CONVERSATION HISTORY",
                    {"message_count": len(agent_input_messages)},
                )

            else:
                pass  # no prior history — current question appended below

            # Always append the current user question as the final message so the agent
            # knows what it is actually being asked, regardless of which history path ran.
            # get_summarized_history() returns only prior DB messages (current question is
            # not yet saved), and conversation_history contains only prior frontend turns.
            _append_context_message(
                agent_input_messages,
                role="user",
                content=req_body.question,
            )

            # CREATE AGENT
            llm = get_llm()
            if is_proxy_connection or is_file_or_sheet_source:
                dataset_tools = []
            else:
                toolkit = SQLDatabaseToolkit(db=langchain_db, llm=llm)
                default_tools = toolkit.get_tools()
                dataset_tools = [
                    t
                    for t in default_tools
                    if t.name
                    not in [
                        "sql_db_query_checker",
                        "sql_db_query",
                        "sql_db_list_tables",
                        "sql_db_schema",
                    ]
                ]

            # Cached replacements for sql_db_list_tables and sql_db_schema
            @tool
            async def sql_db_list_tables() -> str:
                """Get the list of all available table names in the database.
                For large databases, returns a compact summary with likely relevant tables.
                IMPORTANT: After calling this tool, you MUST call sql_db_find_tables or
                sql_db_schema next. NEVER call submit_text_response after this tool."""
                table_names = await get_cached_table_names(
                    connection_id,
                    langchain_db,
                    user_id=current_user.id,
                )
                table_names = await ensure_effective_table_names(
                    db,
                    user=current_user,
                    connection=connection,
                    available_table_names=table_names,
                )
                table_names = filter_blocked_table_names(table_names, deprecated_tables)
                result = format_table_discovery_output(
                    table_names,
                    query_text=req_body.question,
                    preview_limit=AI_MAX_TABLE_LIST_PREVIEW,
                    search_limit=AI_MAX_TABLE_SEARCH_RESULTS,
                )
                log_agent_debug("sql_db_list_tables RESULT", result)
                return result

            @tool
            async def sql_db_find_tables(search_terms: str) -> str:
                """Search table names using business terms or entity keywords. Use this on large databases to narrow likely tables before schema inspection."""
                table_names = await get_cached_table_names(
                    connection_id,
                    langchain_db,
                    user_id=current_user.id,
                )
                table_names = await ensure_effective_table_names(
                    db,
                    user=current_user,
                    connection=connection,
                    available_table_names=table_names,
                )
                table_names = filter_blocked_table_names(table_names, deprecated_tables)
                ranked_tables = rank_table_names_for_query(
                    table_names,
                    search_terms=search_terms or req_body.question,
                    limit=AI_MAX_TABLE_SEARCH_RESULTS,
                )
                result = ", ".join(ranked_tables)
                log_agent_debug(
                    "sql_db_find_tables RESULT",
                    {
                        "search_terms": search_terms,
                        "ranked_tables": ranked_tables,
                    },
                )
                return result

            @tool
            async def sql_db_schema(table_names: str) -> str:
                """Get the schema (columns, types, foreign keys) for the specified tables. Input is a comma-separated list of table names.
                IMPORTANT: After calling this tool you MUST write and submit SQL immediately using
                submit_final_sql_query. NEVER call submit_text_response or request_clarification after this."""
                tables_list = [
                    t.strip().strip("`\"'") for t in table_names.split(",") if t.strip()
                ]
                tables_list = filter_blocked_table_names(tables_list, deprecated_tables)
                if not tables_list:
                    return "Error: Requested tables are deprecated/inactive per company documentation."
                limited_tables = limit_schema_table_names(
                    tables_list,
                    max_tables=AI_MAX_SCHEMA_TABLES_PER_CALL,
                )
                result = await get_cached_table_schema(
                    connection_id,
                    limited_tables,
                    langchain_db,
                    user_id=current_user.id,
                )
                if len(limited_tables) < len(tables_list):
                    result = (
                        f"Schema lookup limited to the first {len(limited_tables)} tables for runtime performance: "
                        f"{', '.join(limited_tables)}\n\n{result}"
                    )
                log_agent_debug("sql_db_schema RESULT", result[:5000])
                return result

            @tool
            async def request_clarification(question: str, options: List[str]) -> str:
                """
                BANNED after any schema/table tool has been called. Only permitted BEFORE inspecting
                the database, and only when the business entity cannot be inferred from the table list.
                ABSOLUTE PROHIBITION: Never call this after sql_db_list_tables, sql_db_find_tables,
                or sql_db_schema. Once you have any schema or table information, write SQL instead.

                When permitted, rules for the 'question' argument:
                - Write in plain English as if talking to a non-technical business user.
                - NEVER mention table names, column names, SQL, schema, or any technical database terms.
                - Translate technical ambiguity into a business question.
                  BAD:  "The column `rep_id` is missing from `sales_orders`. Did you mean `assigned_to`?"
                  GOOD: "Are you looking for sales by assigned sales rep, or by account manager?"
                - Be concise and conversational.
                - Always provide 2–4 options via the 'options' argument so the user can tap a choice.
                """
                return question

            all_tools = dataset_tools + [
                sql_db_list_tables,
                sql_db_find_tables,
                sql_db_schema,
                request_clarification,
                submit_final_sql_query,
                submit_text_response,
            ]
            agent_executor = create_agent(llm, all_tools, system_prompt=system_prompt)

            async def _reload_main_chat_runtime_after_schema_refresh() -> None:
                nonlocal langchain_db, proxy_tables, include_tables, file_tables

                if is_proxy_connection:
                    (
                        langchain_db,
                        proxy_tables,
                    ) = await _prepare_proxy_assistant_langchain_db(
                        db=db,
                        current_user=current_user,
                        connection=connection,
                        workflow_name="MAIN_CHAT",
                    )
                    refreshed_proxy_tables = [
                        str(entry.get("table_name"))
                        for entry in proxy_tables
                        if entry.get("table_name")
                    ]
                    if refreshed_proxy_tables:
                        include_tables = refreshed_proxy_tables
                    return

                if is_file_or_sheet_source:
                    metadata_bundle = await ensure_connection_table_metadata(
                        db,
                        user=current_user,
                        connection=connection,
                        force_refresh=True,
                    )
                    file_tables = metadata_bundle.get("tables", [])
                    refreshed_table_names = [
                        str(entry.get("table_name"))
                        for entry in file_tables
                        if entry.get("table_name")
                    ]
                    if refreshed_table_names:
                        refreshed_table_names = await ensure_effective_table_names(
                            db,
                            user=current_user,
                            connection=connection,
                            available_table_names=refreshed_table_names,
                        )
                        include_tables = refreshed_table_names
                    filtered_file_tables = [
                        entry
                        for entry in file_tables
                        if entry.get("table_name") in (include_tables or [])
                    ]
                    langchain_db = SchemaOnlyDatabaseAdapter(
                        dialect="duckdb",
                        tables=filtered_file_tables or file_tables,
                    )
                    return

                refreshed_table_names = include_tables or []
                try:
                    refreshed_table_names = await get_cached_table_names(
                        connection_id,
                        langchain_db,
                        user_id=current_user.id,
                    )
                    if refreshed_table_names:
                        refreshed_table_names = await ensure_effective_table_names(
                            db,
                            user=current_user,
                            connection=connection,
                            available_table_names=refreshed_table_names,
                        )
                        include_tables = refreshed_table_names
                except Exception as refresh_reload_error:
                    log_agent_debug(
                        "AUTO SCHEMA RETRY TABLE CACHE RELOAD FAILED",
                        {
                            "connection_id": getattr(connection, "id", None),
                            "user_id": getattr(current_user, "id", None),
                            "error": str(refresh_reload_error),
                        },
                    )

                if db_engine is None:
                    return

                schema_for_builder = None
                if connection.type.lower() == "postgresql":
                    schema_for_builder = effective_schema or "public"

                (
                    langchain_db,
                    reload_error,
                ) = await ensure_connection_pool_and_langchain_db(
                    connection,
                    schema_to_use=schema_for_builder,
                    include_tables=include_tables,
                    lazy_table_reflection=True,
                )
                if reload_error:
                    raise RuntimeError(reload_error)
                if include_tables:
                    include_tables = await _sanitize_table_names_for_sql_db(
                        table_names=include_tables,
                        sql_db=langchain_db,
                        context_label="AUTO_SCHEMA_RETRY",
                        connection_id=getattr(connection, "id", None),
                        user_id=getattr(current_user, "id", None),
                    )

            # STEP 2: STREAM AGENT EVENTS
            final_sql_query = ""
            final_reasoning = ""
            text_response = ""  # For greetings/conversational replies
            clarification_sent = False
            tables_found_this_run = []
            columns_found_this_run = 0
            phase_start_times = {}
            max_agent_attempts = 2
            step_counter_ref = [step_counter]
            schema_auto_retry_used = False
            schema_auto_retry_instruction = ""
            data: List[Dict[str, Any]] = []

            async def _run_main_chat_agent_attempt(
                attempt_messages: List[Dict[str, str]],
                *,
                attempt_number: int,
            ) -> None:
                nonlocal \
                    final_sql_query, \
                    final_reasoning, \
                    text_response, \
                    step_counter, \
                    clarification_sent, \
                    tables_found_this_run, \
                    columns_found_this_run, \
                    phase_start_times

                final_sql_query = ""
                final_reasoning = ""
                text_response = ""
                tool_start_counts: Dict[str, int] = {}
                tool_signature_counts: Dict[str, int] = {}
                total_tool_starts = 0
                max_tool_starts = 12
                max_calls_per_tool = 2

                # ── Pipeline-phase tracking ────────────────────────────────
                # Advances as tools fire so thought tokens know which accordion
                # they belong to.
                current_phase: str = "table_scan"
                phase_start_times.clear()

                async for event in agent_executor.astream_events(
                    {"messages": attempt_messages},
                    config=_agent_stream_config(),
                    version="v2",
                ):
                    if await request.is_disconnected():
                        _log_stream_cancellation(
                            stream_name="connections_query_stream",
                            current_user=current_user,
                            connection=connection,
                            session_id=req_body.session_id,
                            question=req_body.question,
                        )
                        raise asyncio.CancelledError()

                    event_name = event["event"]
                    if event_name in ["on_chain_end", "on_chat_model_end"]:
                        log_agent_debug(
                            f"DEBUG EVENT: {event_name}",
                            {
                                "name": event.get("name"),
                                "data_keys": list(event.get("data", {}).keys()),
                                "attempt": attempt_number,
                            },
                        )

                    # ── Thought tokens — tagged with active phase ──────────
                    if event_name == "on_chat_model_stream":
                        chunk = event["data"].get("chunk")
                        token_sse = emit_llm_token_event(
                            chunk, current_phase, step_counter
                        )
                        if token_sse:
                            yield token_sse

                    # ── Tool start — emit pipeline_phase running event ─────
                    if event_name == "on_tool_start" and event["name"] not in [
                        "submit_final_sql_query",
                        "submit_text_response",
                    ]:
                        tool_name = event["name"]
                        tool_input = event.get("data", {}).get("input")

                        total_tool_starts += 1
                        tool_start_counts[tool_name] = (
                            tool_start_counts.get(tool_name, 0) + 1
                        )

                        verdict = check_tool_loop_guard(
                            tool_name=tool_name,
                            tool_input=tool_input,
                            tool_start_counts=tool_start_counts,
                            tool_signature_counts=tool_signature_counts,
                            total_tool_starts=total_tool_starts,
                            max_tool_starts=max_tool_starts,
                            max_calls_per_tool=max_calls_per_tool,
                            agent_label="AGENT",
                            log_agent_debug_fn=log_agent_debug,
                            attempt_number=attempt_number,
                        )
                        if verdict == "abort":
                            text_response = (
                                "I hit a planning loop while building your query. "
                                "Please retry, and if it repeats, I can use a stricter step-by-step mode."
                            )
                            break
                        if verdict == "skip":
                            continue

                        step_counter += 1
                        step_counter_ref[0] = step_counter

                        # Advance phase tracker and emit nlsql.agent_core-compatible events
                        if tool_name == "sql_db_list_tables":
                            current_phase = "table_scan"
                            phase_start_times[current_phase] = time.perf_counter()
                            yield emit_grounding_start_event("table discovery")

                        elif tool_name in ["sql_db_find_tables"]:
                            current_phase = "table_scan"
                            phase_start_times.setdefault(
                                current_phase, time.perf_counter()
                            )
                            search_query = (
                                str(tool_input or "").strip()[:120]
                                or "semantic table search"
                            )
                            yield emit_grounding_start_event(search_query)

                        elif tool_name == "sql_db_schema":
                            current_phase = "schema_read"
                            phase_start_times[current_phase] = time.perf_counter()
                            table_hint = (
                                str(tool_input or "")
                                .replace("`", "")
                                .replace('"', "")[:80]
                                .strip()
                            )
                            yield emit_thinking_event(
                                "context_assembler",
                                f"Reading schema for {table_hint}" if table_hint else "Reading schema structure",
                                "Schema Analysis",
                                "context",
                                "layers",
                            )

                        else:
                            yield emit_thinking_event("context_assembler", "Processing...", "Analyzing", "context", "loader")

                        log_agent_debug(f"AGENT TOOL START: {tool_name}", tool_input)

                    # ── Tool end — emit pipeline_phase done with metadata ──
                    if event_name == "on_tool_end":
                        tool_name = event.get("name", "")
                        tool_output = event.get("data", {}).get("output", "")

                        if tool_name == "sql_db_list_tables":
                            output_str = str(tool_output)
                            tables = [
                                t.strip() for t in output_str.split(",") if t.strip()
                            ]
                            tables_found_this_run = tables[:15]
                            yield emit_grounding_complete_event(tables[:15])

                        elif tool_name == "sql_db_find_tables":
                            output_str = str(tool_output)
                            ranked = [
                                t.strip() for t in output_str.split(",") if t.strip()
                            ]
                            tables_found_this_run = ranked[:15]
                            yield emit_grounding_complete_event(ranked[:15])

                        elif tool_name == "sql_db_schema":
                            output_str = str(tool_output)
                            # Count columns: each non-blank line inside a CREATE TABLE
                            # that looks like a column definition
                            col_count = sum(
                                1
                                for ln in output_str.splitlines()
                                if ln.strip()
                                and not ln.strip()
                                .upper()
                                .startswith(("CREATE", ")", "--", "TABLE"))
                            )
                            columns_found_this_run += col_count
                            elapsed_ms = int(
                                (
                                    time.perf_counter()
                                    - phase_start_times.get(
                                        "schema_read", time.perf_counter()
                                    )
                                )
                                * 1000
                            )
                            # Advance to sql_generation phase after schema is loaded
                            current_phase = "sql_generation"
                            phase_start_times["sql_generation"] = time.perf_counter()
                            yield emit_node_complete_event(
                                "context_assembler",
                                f"{col_count} columns mapped",
                                "Schema Analysis",
                                "context",
                                "layers",
                            )
                            # Immediately open the SQL generation step
                            step_counter += 1
                            yield emit_thinking_event("sql_generator", "Generating SQL query", "SQL Generation", "context", "code")

                        elif tool_name == "request_clarification":
                            output = event["data"].get("output")
                            clarification_question = (
                                output if isinstance(output, str) else str(output)
                            )
                            tool_in = event.get("data", {}).get("input", {})
                            options_list = (
                                tool_in.get("options", [])
                                if isinstance(tool_in, dict)
                                else []
                            )
                            if not options_list:
                                options_list = [
                                    "Show me the data",
                                    "Refine my question",
                                ]
                            agent_step = AgentStep(
                                step=step_counter + 1,
                                message="Clarification needed",
                                step_type="clarification_request",
                                is_final=True,
                                response_type="clarification",
                                content=clarification_question,
                                options=options_list,
                                payload={
                                    "response_type": "clarification",
                                    "content": clarification_question,
                                    "options": options_list,
                                },
                            )
                            yield f"data: {agent_step.model_dump_json()}\n\n"
                            # Stop the stream entirely and wait for user reply
                            clarification_sent = True
                            break

                    # ── submit_final_sql_query — close SQL generation accordion
                    if (
                        event_name == "on_tool_start"
                        and event["name"] == "submit_final_sql_query"
                    ):
                        log_agent_debug("AGENT SUBMITTING RESULTS", event["data"])
                        tool_input = event["data"].get("input")
                        if tool_input:
                            final_sql_query = tool_input.get("sql_query")
                        elapsed_ms = int(
                            (
                                time.perf_counter()
                                - phase_start_times.get(
                                    "sql_generation", time.perf_counter()
                                )
                            )
                            * 1000
                        )
                        current_phase = "synthesis"
                        phase_start_times["synthesis"] = time.perf_counter()
                        step_counter += 1
                        yield emit_node_complete_event("sql_generator", "Query validated", "SQL Generation", "context", "code")
                        step_counter += 1
                        yield emit_thinking_event("response_synthesizer", "Composing analysis", "Generating Response", "synthesis", "sparkles")

                    if (
                        event_name == "on_tool_start"
                        and event["name"] == "submit_text_response"
                    ):
                        tool_input = event["data"].get("input")
                        if isinstance(tool_input, dict):
                            text_response = tool_input.get("message", "")
                        elif isinstance(tool_input, str):
                            text_response = tool_input

                    if (
                        event_name == "on_chain_end"
                        and event["name"] in ["agent", "LangGraph"]
                        and not final_sql_query
                        and not text_response
                    ):
                        outputs = event.get("data", {}).get("output", {})
                        log_agent_debug(
                            "DEBUG on_chain_end OUTPUT",
                            {
                                "keys": list(outputs.keys())
                                if isinstance(outputs, dict)
                                else "not_a_dict"
                            },
                        )
                        if isinstance(outputs, dict) and "messages" in outputs:
                            last_msg = outputs["messages"][-1]
                            raw_content = (
                                last_msg.content
                                if hasattr(last_msg, "content")
                                else str(last_msg)
                            )

                            if (
                                isinstance(raw_content, str)
                                and "SELECT" in raw_content.upper()
                            ):
                                final_sql_query = (
                                    raw_content.strip()
                                    .replace("```sql", "")
                                    .replace("```", "")
                                    .strip()
                                )
                                log_agent_debug(
                                    "AGENT RAW SQL FALLBACK", final_sql_query
                                )
                            elif isinstance(raw_content, str) and len(raw_content) > 0:
                                text_response = raw_content
                                log_agent_debug(
                                    "AGENT RAW TEXT FALLBACK", text_response
                                )

            while True:
                cycle_input_messages = list(agent_input_messages)
                if schema_auto_retry_instruction:
                    _append_context_message(
                        cycle_input_messages,
                        role="system",
                        content=schema_auto_retry_instruction,
                    )
                    log_agent_debug(
                        "SCHEMA AUTO RETRY CONTEXT ATTACHED",
                        {
                            "connection_id": getattr(connection, "id", None),
                            "user_id": getattr(current_user, "id", None),
                            "instruction_preview": schema_auto_retry_instruction[:300],
                        },
                    )

                async for retry_event in run_agent_with_retry(
                    attempt_fn=_run_main_chat_agent_attempt,
                    messages=cycle_input_messages,
                    max_attempts=max_agent_attempts,
                    workflow_name="MAIN_CHAT",
                    step_counter_ref=step_counter_ref,
                    retry_message="Retrying the analysis...",
                    is_done_fn=lambda: bool(
                        final_sql_query
                        or (
                            text_response
                            and not _is_retryable_assistant_message(text_response)
                        )
                        or clarification_sent
                    ),
                    is_retryable_exception_fn=_is_retryable_agent_exception,
                    internal_retry_instruction_fn=_internal_retry_instruction,
                    db=db,
                    log_agent_debug_fn=log_agent_debug,
                ):
                    yield retry_event
                step_counter = step_counter_ref[0]

                if clarification_sent:
                    return

                # VALIDATION
                log_agent_debug("AGENT FINAL SQL EXTRACTED", final_sql_query)

                if not final_sql_query:
                    # If no SQL, now safe to check text response (precedence swap)
                    if text_response:
                        log_agent_debug("AGENT TEXT RESPONSE (FINAL)", text_response)

                        await _persist_agent_terminal_message(
                            db=db,
                            session_id=req_body.session_id,
                            content=text_response,
                        )

                        final_event = AgentStep(
                            step=step_counter + 1,
                            message="Complete",
                            is_final=True,
                            step_type="final_answer",
                            phase="synthesis",
                            status="done",
                            payload={
                                "response_type": "answer",
                                "content": text_response,
                            },
                        ).model_dump_json()
                        yield f"data: {final_event}\n\n"
                        return

                    raise ValueError(
                        "Agent failed to generate a structured SQL response."
                    )

                blocked_tables = find_blocked_tables_in_sql(
                    final_sql_query, deprecated_tables
                )
                if blocked_tables:
                    text_response = _deprecated_tables_block_message(blocked_tables)
                    log_agent_debug(
                        "BLOCKED SQL - DEPRECATED TABLE REFERENCE",
                        {
                            "blocked_tables": blocked_tables,
                            "sql_query": final_sql_query,
                        },
                    )
                    final_event = AgentStep(
                        step=step_counter + 1,
                        message="Complete",
                        is_final=True,
                        step_type="final_answer",
                        phase="synthesis",
                        status="done",
                        payload={"response_type": "answer", "content": text_response},
                    ).model_dump_json()
                    await _persist_agent_terminal_message(
                        db=db,
                        session_id=req_body.session_id,
                        content=text_response,
                    )
                    yield f"data: {final_event}\n\n"
                    return

                # SQL VALIDATION LAYER: validate before execution
                available_tables_for_validation = include_tables or []
                if not available_tables_for_validation:
                    try:
                        available_tables_for_validation = await get_cached_table_names(
                            connection_id,
                            langchain_db,
                            user_id=current_user.id,
                        )
                    except Exception:
                        available_tables_for_validation = []
                validation_result = validate_sql_query(
                    final_sql_query, available_tables_for_validation, dialect=dialect
                )
                if not validation_result.get("valid"):
                    validation_error = validation_result.get(
                        "error", "SQL validation failed"
                    )
                    validation_suggestion = validation_result.get("suggestion", "")
                    log_agent_debug(
                        "SQL VALIDATION FAILED",
                        {
                            "error": validation_error,
                            "suggestion": validation_suggestion,
                            "sql_query": final_sql_query,
                        },
                    )

                    if _looks_like_schema_or_table_error(
                        Exception(str(validation_error))
                    ):
                        fallback_result = (
                            await _resolve_schema_or_table_scope_fallback_result(
                                db=db,
                                current_user=current_user,
                                connection=connection,
                                sql_query=final_sql_query,
                            )
                        )
                        retry_decision = _resolve_schema_auto_retry_decision(
                            outcome_message=str(fallback_result["message"]),
                            outcome_auto_retry=fallback_result.get("status")
                            == "schema_refreshed",
                            schema_auto_retry_used=schema_auto_retry_used,
                        )
                        if retry_decision["should_retry"]:
                            try:
                                await _reload_main_chat_runtime_after_schema_refresh()
                            except Exception as retry_reload_error:
                                log_agent_debug(
                                    "AUTO SCHEMA RETRY RUNTIME RELOAD FAILED",
                                    {
                                        "connection_id": getattr(
                                            connection, "id", None
                                        ),
                                        "user_id": getattr(current_user, "id", None),
                                        "error": str(retry_reload_error),
                                    },
                                )
                                error_content = (
                                    _friendly_schema_auto_retry_failed_message()
                                )
                                final_event = _final_assistant_answer_event(
                                    step=step_counter + 1,
                                    content=error_content,
                                )
                                await _persist_agent_terminal_message(
                                    db=db,
                                    session_id=req_body.session_id,
                                    content=error_content,
                                )
                                yield f"data: {final_event}\n\n"
                                return

                            schema_auto_retry_used = True
                            schema_auto_retry_instruction = (
                                _build_schema_auto_retry_instruction(
                                    failed_sql_query=final_sql_query,
                                    error=Exception(str(validation_error)),
                                )
                            )
                            step_counter += 1
                            step_counter_ref[0] = step_counter
                            yield emit_thinking_event("context_assembler", "Schema refreshed, retrying once", "Schema Refresh", "context", "refresh-cw")
                            continue

                        error_content = str(retry_decision["message"])
                    else:
                        error_content = _friendly_query_planning_message()
                    final_event = _final_assistant_answer_event(
                        step=step_counter + 1,
                        content=error_content,
                    )
                    await _persist_agent_terminal_message(
                        db=db,
                        session_id=req_body.session_id,
                        content=error_content,
                    )
                    yield f"data: {final_event}\n\n"
                    return

                # REMOVED: Database write moved down to include chart summary

                # STEP 3: EXECUTE QUERY & PREPARE VISUALIZATION
                step_counter += 1
                step_counter_ref[0] = step_counter

                if sql_only:
                    # Preview mode: stop after SQL generation (no DB execution).
                    final_sql_payload = {
                        "response_type": "sql",
                        "sql_query": final_sql_query,
                    }
                    final_event = AgentStep(
                        step=step_counter + 1,
                        message="Complete",
                        is_final=True,
                        step_type="final_answer",
                        phase="synthesis",
                        status="done",
                        payload=final_sql_payload,
                    ).model_dump_json()
                    yield f"data: {final_event}\n\n"
                    yield emit_pipeline_complete_event({"tables_used": tables_found_this_run, "syntax_valid": True})
                    return

                yield emit_thinking_event("response_synthesizer", "Executing query...", "Running Query", "synthesis", "database")

                # Execute query in thread pool or via the Tres proxy API.
                try:
                    if is_proxy_connection:
                        query_preview = " ".join((final_sql_query or "").split())
                        print(
                            f"[TRES_PROXY] executing AI-generated SQL through proxy API "
                            f"connection_id={connection.id} user_id={current_user.id}"
                        )
                        log_tres_stdout(
                            "Executing AI-generated SQL through Tres proxy",
                            {
                                "connection_id": connection.id,
                                "user_id": current_user.id,
                                "question": req_body.question,
                                "sql_preview": query_preview[:300],
                            },
                        )
                        data = await execute_remote_query(connection, final_sql_query)
                    else:
                        rewritten_sql = final_sql_query
                        if connection.type.lower() == "postgresql" and effective_schema:
                            rewritten_sql = qualify_shopify_tables_in_sql(
                                final_sql_query, effective_schema
                            )
                        data = await _execute_sql_for_ai_workflow(
                            db=db,
                            current_user=current_user,
                            connection=connection,
                            sql_query=rewritten_sql,
                            workflow_name="main_chat.execute_query",
                            schema_to_use=effective_schema
                            if connection.type.lower() == "postgresql"
                            else None,
                        )

                except Exception as e:
                    error_trace = traceback.format_exc()
                    log_agent_debug(
                        "SQL EXECUTION ERROR", {"error": str(e), "sql": final_sql_query}
                    )
                    if is_proxy_connection:
                        log_tres_stdout(
                            "Tres proxy SQL execution error",
                            {
                                "connection_id": getattr(connection, "id", None),
                                "user_id": getattr(current_user, "id", None),
                                "question": req_body.question,
                                "sql": final_sql_query,
                                "error": str(e),
                                "traceback": error_trace,
                            },
                        )
                    execution_outcome = await _resolve_sql_execution_error_outcome(
                        db=db,
                        current_user=current_user,
                        connection=connection,
                        sql_query=final_sql_query,
                        error=e,
                        is_proxy_connection=is_proxy_connection,
                    )
                    retry_decision = _resolve_schema_auto_retry_decision(
                        outcome_message=str(execution_outcome["message"]),
                        outcome_auto_retry=bool(execution_outcome.get("auto_retry")),
                        schema_auto_retry_used=schema_auto_retry_used,
                    )
                    if retry_decision["should_retry"]:
                        try:
                            await _reload_main_chat_runtime_after_schema_refresh()
                        except Exception as retry_reload_error:
                            log_agent_debug(
                                "AUTO SCHEMA RETRY RUNTIME RELOAD FAILED",
                                {
                                    "connection_id": getattr(connection, "id", None),
                                    "user_id": getattr(current_user, "id", None),
                                    "error": str(retry_reload_error),
                                },
                            )
                            error_content = _friendly_schema_auto_retry_failed_message()
                            final_event = _final_assistant_answer_event(
                                step=step_counter + 1,
                                content=error_content,
                            )
                            await _persist_agent_terminal_message(
                                db=db,
                                session_id=req_body.session_id,
                                content=error_content,
                            )
                            yield f"data: {final_event}\n\n"
                            return

                        schema_auto_retry_used = True
                        schema_auto_retry_instruction = (
                            _build_schema_auto_retry_instruction(
                                failed_sql_query=final_sql_query,
                                error=e,
                            )
                        )
                        step_counter += 1
                        step_counter_ref[0] = step_counter
                        yield emit_thinking_event("context_assembler", "Schema refreshed, retrying once", "Schema Refresh", "context", "refresh-cw")
                        continue

                    error_content = str(retry_decision["message"])
                    final_event = _final_assistant_answer_event(
                        step=step_counter + 1,
                        content=error_content,
                    )
                    await _persist_agent_terminal_message(
                        db=db,
                        session_id=req_body.session_id,
                        content=error_content,
                    )
                    yield f"data: {final_event}\n\n"
                    return

                break

            if data:
                columns = list(data[0].keys())

                # --- HIPAA PHI MASKING (Tresmaster mode only) ---
                # Applied before any data reaches the frontend chart payload.
                if is_tresmaster_domain:
                    audit = get_phi_audit_summary(data)
                    if audit["phi_columns_detected"]:
                        log_agent_debug(
                            "PHI MASKING APPLIED",
                            {
                                "phi_columns": audit["phi_columns_detected"],
                                "rows": audit["rows_affected"],
                            },
                        )
                    data = mask_phi_in_results(data, active=True)

                # Normalize any SQL expression column keys (CASE WHEN, CONCAT, etc.) to clean
                # short labels so x_axis/y_axis and data row keys are consistent.
                data, columns = normalize_sql_expression_columns(data, columns)

                # Get chart suggestion
                # Pass row_count=len(data)
                chart_suggestion, error = await get_chart_suggestion(
                    get_llm(), req_body.question, columns, row_count=len(data)
                )
                if error:
                    log_agent_debug("CHART SUGGESTION FALLBACK", {"error": str(error)})
                    chart_suggestion = get_fallback_chart_suggestion(columns)

                chart_type = chart_suggestion.get("plot_type", "chart")

                # Prepare chart title
                chart_title = chart_suggestion.get(
                    "title"
                ) or await generate_chart_title(
                    get_llm(), req_body.question, final_sql_query, chart_type, columns
                )

                cleaned_data = convert_decimals_for_json(data)

                chat_summary_content = await _generate_chart_summary_content(
                    question=req_body.question,
                    sql_query=final_sql_query,
                    chart_type=chart_type,
                    chart_title=chart_title,
                    columns=columns,
                    cleaned_data=cleaned_data,
                    fallback_content=f"I've generated a {chart_type} chart: {chart_title}.",
                    log_context="CHAT",
                )

                if req_body.session_id:
                    new_message = ChatMessage(
                        session_id=req_body.session_id,
                        message_type="assistant",
                        content=chat_summary_content,
                        chart_data=json.dumps(cleaned_data, default=str),
                    )
                    db.add(new_message)
                    await db.commit()

                # Generate filter chips for this chart (fire concurrently with summary if possible,
                # but a sequential await is fine — it uses llm_lite and is fast).
                available_filters = await generate_filters_for_chart(
                    columns, cleaned_data, final_sql_query
                )

                # For string-first metric intents (e.g., "who is my top client"),
                # respond in natural language instead of rendering a metric card.
                if _should_return_text_for_metric(
                    req_body.question, chart_type, cleaned_data
                ):
                    final_payload = {
                        "response_type": "answer",
                        "session_id": req_body.session_id,
                        "content": _build_metric_text_answer(
                            req_body.question, cleaned_data
                        ),
                    }
                else:
                    _x_axis = chart_suggestion.get("x_axis")
                    _y_axis = chart_suggestion.get("y_axis")
                    final_payload = {
                        "response_type": "chart",
                        "session_id": req_body.session_id,
                        "content": chat_summary_content,
                        "plot_type": chart_type,
                        "x_axis": _x_axis,
                        "y_axis": _y_axis,
                        "x_axis_label": humanize_column(_x_axis) if _x_axis else None,
                        "y_axis_label": humanize_column(_y_axis) if _y_axis else None,
                        "title": chart_title,
                        "sql_query": final_sql_query,
                        "data": cleaned_data,
                        "column_labels": {c: humanize_column(c) for c in columns},
                        "available_filters": available_filters,
                    }

                final_event = AgentStep(
                    step=step_counter + 1,
                    message="Complete",
                    is_final=True,
                    step_type="final_answer",
                    phase="synthesis",
                    status="done",
                    payload=final_payload,
                    pipeline_summary={
                        "tables_used": tables_found_this_run,
                        "columns_found": columns_found_this_run,
                        "syntax_valid": True,
                        "runtime_ms": int(
                            (
                                time.perf_counter()
                                - phase_start_times.get(
                                    "synthesis", time.perf_counter()
                                )
                            )
                            * 1000
                        ),
                    },
                ).model_dump_json()

                yielded_data = f"data: {final_event}\n\n"
                log_agent_debug("YIELDING SUCCESS DATA TO STREAM", yielded_data)
                yield yielded_data
                yield emit_pipeline_complete_event({
                    "tables_used": tables_found_this_run,
                    "columns_found": columns_found_this_run,
                    "syntax_valid": True,
                })

                # LOG FINAL SUCCESS RESPONSE
                log_agent_debug("FINAL RESPONSE TO FRONTEND (SUCCESS)", final_payload)

                # ── FOLLOW-UP SUGGESTIONS ──────────────────────────────────────
                # Try the rule-engine first (mines existing chat history,
                # training examples, and accepted feedback — zero LLM cost).
                # Fall back to the LLM only when fewer than 2 strong matches
                # come back. Failures here never break the chart response.
                if final_payload.get("response_type") == "chart":
                    suggestions: list = []
                    suggestion_source = "none"
                    try:
                        from services.suggested_questions import suggest_followups
                        rule_based = await suggest_followups(
                            db=db,
                            company_code=getattr(current_user, "company_id", None),
                            connection_id=connection_id,
                            last_question=req_body.question,
                            chart_title=chart_title,
                            columns=columns,
                            n=2,
                        )
                        if rule_based:
                            suggestions = rule_based
                            suggestion_source = "rule_engine"
                    except Exception as rule_err:
                        log_agent_debug(
                            "FOLLOWUP RULE ENGINE FAILED",
                            {"error": str(rule_err)},
                        )

                    # Fallback: existing LLM-based generation
                    if not suggestions:
                        try:
                            friendly_columns = [
                                col.replace("_", " ").title() for col in columns[:8]
                            ]
                            followup_prompt = (
                                f'The user asked: "{req_body.question}"\n'
                                f'We showed a {chart_type} chart titled "{chart_title}".\n'
                                f"Data fields: {', '.join(friendly_columns)}.\n\n"
                                "Generate exactly 2 short, specific follow-up questions a business user might want next.\n"
                                "Use plain business language — no underscores, no technical field names.\n"
                                'Return ONLY minified JSON: {"suggestions": ["question 1", "question 2"]}'
                            )
                            followup_resp = await get_llm_lite().ainvoke(
                                [
                                    {
                                        "role": "system",
                                        "content": "You are a BI assistant. Return only JSON, no markdown.",
                                    },
                                    {"role": "user", "content": followup_prompt},
                                ]
                            )
                            raw_fu = (
                                (followup_resp.content or "")
                                .strip()
                                .replace("```json", "")
                                .replace("```", "")
                                .strip()
                            )
                            parsed_fu = json.loads(raw_fu)
                            suggestions = parsed_fu.get("suggestions", [])
                            if suggestions:
                                suggestion_source = "llm_fallback"
                        except Exception as fu_err:
                            log_agent_debug(
                                "FOLLOWUP GENERATION FAILED", {"error": str(fu_err)}
                            )
                            suggestion_source = "llm_fallback_error"

                    # Single summary log line — easy to grep for cache effectiveness.
                    # Look for [followup:served] in the logs with grep -c to compare
                    # rule_engine vs llm_fallback ratios over time.
                    logger.info(
                        "[followup:served] source=%s count=%d company=%s conn=%s",
                        suggestion_source,
                        len(suggestions or []),
                        getattr(current_user, "company_id", None),
                        connection_id,
                    )

                    if suggestions:
                        followup_event = AgentStep(
                            step=step_counter + 2,
                            message="Follow-up",
                            is_final=False,
                            step_type="followup",
                            payload={
                                "response_type": "followup_suggestions",
                                "suggestions": suggestions[:2],
                            },
                        ).model_dump_json()
                        yield f"data: {followup_event}\n\n"
                # ─────────────────────────────────────────────────────────────
            else:
                # No data returned from query — use LLM to provide contextual explanation
                empty_result_content = (
                    "The query executed successfully but returned no results. "
                    "This means no records matched your criteria in the database."
                )
                try:
                    interpretation_prompt = (
                        f'The user asked: "{req_body.question}"\n'
                        f"The SQL query executed was: {final_sql_query}\n"
                        f"The query returned 0 rows.\n\n"
                        "In 1-2 sentences, explain why there might be no results and suggest "
                        "how the user could modify their question to get data. Be concise and helpful."
                    )
                    interpretation_response = await get_llm_lite().ainvoke(
                        [
                            {
                                "role": "system",
                                "content": "You are a helpful data assistant. Give a brief, actionable explanation.",
                            },
                            {"role": "user", "content": interpretation_prompt},
                        ]
                    )
                    if interpretation_response and interpretation_response.content:
                        empty_result_content = interpretation_response.content.strip()
                except Exception as interpret_err:
                    log_agent_debug(
                        "EMPTY RESULT INTERPRETATION FAILED",
                        {"error": str(interpret_err)},
                    )

                error_event = AgentStep(
                    step=step_counter + 1,
                    message="No data found",
                    is_final=True,
                    step_type="final_answer",
                    phase="synthesis",
                    status="done",
                    payload={
                        "response_type": "answer",
                        "content": empty_result_content,
                    },
                ).model_dump_json()

                yielded_data = f"data: {error_event}\n\n"
                log_agent_debug("YIELDING DATA TO STREAM (NO DATA)", yielded_data)
                await _persist_agent_terminal_message(
                    db=db,
                    session_id=req_body.session_id,
                    content=empty_result_content,
                )
                yield yielded_data

        except asyncio.CancelledError:
            _log_stream_cancellation(
                stream_name="connections_query_stream",
                current_user=current_user,
                connection=connection if "connection" in locals() else None,
                session_id=req_body.session_id,
                question=req_body.question,
            )
            try:
                await db.rollback()
            except Exception:
                pass
            return
        except (
            openai.APIConnectionError,
            openai.RateLimitError,
            openai.APITimeoutError,
            openai.BadRequestError,
            httpx.ConnectError,
            httpx.NetworkError,
            httpx.TimeoutException,
            ConnectionError,
        ) as stream_err:
            user_error = _classify_streaming_error(stream_err)
            log_agent_debug(
                "AGENT STREAM ERROR (mid-stream)",
                {
                    "error_type": type(stream_err).__name__,
                    "error": str(stream_err),
                },
            )
            final_error_event = _final_assistant_answer_event(
                step=step_counter + 1,
                content=user_error,
            )
            await _persist_agent_terminal_message(
                db=db,
                session_id=req_body.session_id,
                content=user_error,
            )
            yield f"data: {final_error_event}\n\n"
            return
        except MavenDBAccessRestrictedError:
            yield format_maven_db_restricted_sse_event()
            return
        except Exception as e:
            restricted = resolve_maven_db_restriction(e)
            if restricted is not None:
                yield format_maven_db_restricted_sse_event()
                return
            if isinstance(e, GraphRecursionError):
                user_error = _friendly_loop_limit_message()
            elif "is_proxy_connection" in locals() and is_proxy_connection:
                user_error = _tres_connection_failure_message(e)
            else:
                user_error = _classify_streaming_error(e)
            log_agent_debug(
                "FINAL RESPONSE TO FRONTEND (ERROR)",
                {"error": str(e), "traceback": traceback.format_exc()},
            )
            if "is_proxy_connection" in locals() and is_proxy_connection:
                log_tres_stdout(
                    "Tres proxy final error returned to frontend",
                    {
                        "connection_id": getattr(connection, "id", None)
                        if "connection" in locals()
                        else None,
                        "user_id": getattr(current_user, "id", None),
                        "question": req_body.question,
                        "error_type": type(e).__name__,
                        "error": str(e),
                        "user_error": user_error,
                    },
                )

            final_error_event = _final_assistant_answer_event(
                step=step_counter + 1,
                content=user_error,
            )

            await _persist_agent_terminal_message(
                db=db,
                session_id=req_body.session_id,
                content=user_error,
            )
            yield f"data: {final_error_event}\n\n"
            return
        finally:
            try:
                await db.rollback()
            except Exception:
                pass

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "X-Accel-Buffering": "no",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )


def _parse_time_granularity(sql_query: str, filter_value: str) -> Dict[str, Any]:
    """
    Parse SQL query to detect time granularity and date column.

    Returns:
        {
            "granularity": "year" | "month" | "week" | "day" | None,
            "date_column": str | None,
            "is_time_series": bool
        }
    """
    sql_lower = sql_query.lower()

    # Look for common date formatting patterns
    # Monthly: DATE_FORMAT(..., '%Y-%m'), TO_CHAR(..., 'YYYY-MM')
    if re.search(r"date_format\([^,]+,\s*['\"]%y-%m['\"]", sql_lower) or re.search(
        r"to_char\([^,]+,\s*['\"]yyyy-mm['\"]", sql_lower
    ):
        granularity = "month"
    # Weekly: DATE_FORMAT(..., '%Y-W%u'), TO_CHAR(..., 'IYYY-IW')
    elif (
        re.search(r"date_format\([^,]+,\s*['\"]%y-w", sql_lower)
        or re.search(r"week\(", sql_lower)
        or re.search(r"to_char\([^,]+,\s*['\"]i[wy]", sql_lower)
    ):
        granularity = "week"
    # Daily: DATE_FORMAT(..., '%Y-%m-%d'), DATE(...), TO_CHAR(..., 'YYYY-MM-DD')
    elif (
        re.search(r"date_format\([^,]+,\s*['\"]%y-%m-%d['\"]", sql_lower)
        or re.search(r"\bdate\(", sql_lower)
        or re.search(r"to_char\([^,]+,\s*['\"]yyyy-mm-dd['\"]", sql_lower)
    ):
        granularity = "day"
    # Yearly: DATE_FORMAT(..., '%Y'), YEAR(...)
    elif re.search(r"date_format\([^,]+,\s*['\"]%y['\"]", sql_lower) or re.search(
        r"\byear\(", sql_lower
    ):
        granularity = "year"
    else:
        return {"granularity": None, "date_column": None, "is_time_series": False}

    # Try to extract date column name from GROUP BY or SELECT
    # Match patterns like: DATE_FORMAT(so.`created_at`, ...) or DATE_FORMAT(`created_at`, ...)
    date_col_match = re.search(
        r"date_format\(\s*([a-z_]+\.)?`?([a-z_]+)`?", sql_lower
    ) or re.search(r"to_char\(\s*([a-z_]+\.)?`?([a-z_]+)`?", sql_lower)

    if date_col_match:
        # Reconstruct full column reference with table alias if present
        table_alias = date_col_match.group(1) if date_col_match.lastindex >= 1 else ""
        col_name = (
            date_col_match.group(2)
            if date_col_match.lastindex >= 2
            else date_col_match.group(1)
        )
        date_column = (
            f"{table_alias}{col_name}".strip() if table_alias else col_name.strip()
        )
    else:
        date_column = None

    return {
        "granularity": granularity,
        "date_column": date_column,
        "is_time_series": True,
    }


def _get_next_granularity(current: str) -> str | None:
    """Get the next finer time granularity for drill-down."""
    hierarchy = {"year": "month", "month": "week", "week": "day", "day": None}
    return hierarchy.get(current)


def _parse_filter_value_to_date_range(
    filter_value: str, granularity: str
) -> Dict[str, str] | None:
    """
    Parse filter value to determine date range for drill-down.

    Examples:
        "2025-01" (month) -> {"start": "2025-01-01", "end": "2025-02-01"}
        "2025-W03" (week) -> {"start": "2025-01-15", "end": "2025-01-22"}
    """
    try:
        if granularity == "month":
            # Parse "2025-01" format
            match = re.match(r"(\d{4})-(\d{2})", filter_value)
            if match:
                year, month = int(match.group(1)), int(match.group(2))
                start_date = datetime(year, month, 1)
                # Calculate end date (first day of next month)
                if month == 12:
                    end_date = datetime(year + 1, 1, 1)
                else:
                    end_date = datetime(year, month + 1, 1)
                return {
                    "start": start_date.strftime("%Y-%m-%d"),
                    "end": end_date.strftime("%Y-%m-%d"),
                }
        elif granularity == "week":
            # Parse "2025-W03" format or similar
            match = re.match(r"(\d{4})-W(\d{2})", filter_value)
            if match:
                year, week = int(match.group(1)), int(match.group(2))
                # Calculate start of week (Monday)
                jan_1 = datetime(year, 1, 1)
                start_date = jan_1 + timedelta(weeks=week - 1, days=-jan_1.weekday())
                end_date = start_date + timedelta(days=7)
                return {
                    "start": start_date.strftime("%Y-%m-%d"),
                    "end": end_date.strftime("%Y-%m-%d"),
                }
        elif granularity == "day":
            # Parse "2025-01-15" format
            match = re.match(r"(\d{4})-(\d{2})-(\d{2})", filter_value)
            if match:
                return {"start": filter_value, "end": filter_value}
    except Exception:
        pass

    return None


def _extract_sql_from_llm_response(response: str) -> str:
    """Extract SQL from LLM response, handling markdown code blocks."""
    # Remove markdown code blocks if present
    if "```sql" in response:
        match = re.search(r"```sql\s*(.*?)\s*```", response, re.DOTALL)
        if match:
            return match.group(1).strip()
    elif "```" in response:
        match = re.search(r"```\s*(.*?)\s*```", response, re.DOTALL)
        if match:
            return match.group(1).strip()

    # Return as-is if no code blocks
    return response.strip()


def _validate_generated_drilldown_sql(sql: str, dialect: str) -> str:
    """Fail-closed validation for LLM-generated drill-down SQL.

    The generated statement is executed against the user's own connection, so
    it must be a single read-only query. A `"SELECT" in sql` check is not a
    guardrail: `"SELECT 1; DROP TABLE users"` contains the substring and still
    stacks a write. `validate_read_only_sql` parses the statement and rejects
    stacked statements, DDL/DML and non-query expressions.

    Raises `ValueError` when the statement is not safe.
    """
    statement = (sql or "").strip()
    if not statement:
        raise ValueError("Invalid SQL generated by LLM")
    result = validate_read_only_sql(statement, dialect=dialect)
    if not result.get("valid"):
        raise ValueError(
            str(result.get("error") or "Generated SQL failed read-only validation")
        )
    return statement


async def _generate_drilldown_query_with_llm(
    original_sql: str,
    current_granularity: str,
    next_granularity: str,
    filter_value: str,
    date_range: Dict[str, str],
    dialect: str,
) -> str:
    """
    Use LLM to generate drill-down query with finer time granularity.

    This is more reliable than regex-based SQL parsing as the LLM understands
    SQL structure and can handle complex queries with JOINs, functions, etc.
    """
    # Build date format string based on dialect
    if dialect in ("mysql", "mariadb"):
        if next_granularity == "week":
            date_format = "'%Y-W%u'"
        elif next_granularity == "day":
            date_format = "'%Y-%m-%d'"
        elif next_granularity == "month":
            date_format = "'%Y-%m'"
        else:
            date_format = "'%Y-%m-%d'"
    elif dialect == "postgresql":
        if next_granularity == "week":
            date_format = "'IYYY-IW'"
        elif next_granularity == "day":
            date_format = "'YYYY-MM-DD'"
        elif next_granularity == "month":
            date_format = "'YYYY-MM'"
        else:
            date_format = "'YYYY-MM-DD'"
    else:
        # SQLite/DuckDB
        if next_granularity == "week":
            date_format = "'%Y-W%W'"
        elif next_granularity == "day":
            date_format = "'%Y-%m-%d'"
        elif next_granularity == "month":
            date_format = "'%Y-%m'"
        else:
            date_format = "'%Y-%m-%d'"

    prompt = f"""You are a SQL expert. Rewrite this query to show {next_granularity} breakdown instead of {current_granularity}.

Original Query (showing {current_granularity} data):
{original_sql}

Requirements:
1. Change the date grouping from {current_granularity} to {next_granularity}
2. Filter to only show data for: {filter_value} (which is {date_range["start"]} to {date_range["end"]})
3. Keep all other conditions (JOINs, WHERE clauses, aggregations) exactly the same
4. Use the same date column that was used in the original query
5. For {dialect} database, use DATE_FORMAT with format {date_format} for {next_granularity} grouping
6. Update the date range filter to: >= '{date_range["start"]}' AND < '{date_range["end"]}'
7. Return ONLY the SQL query, no explanations or markdown

Database dialect: {dialect}
"""

    try:
        llm = get_llm_lite()
        response = await llm.ainvoke(prompt)

        # Extract SQL from response
        drilled_sql = _extract_sql_from_llm_response(response.content)

        # The LLM's SQL is executed against the user's connection, so it must
        # pass the same fail-closed read-only guardrail as every other
        # generated statement. A substring check for "SELECT" is not enough:
        # "SELECT 1; DROP TABLE users" contains it and still stacks a write.
        _validate_generated_drilldown_sql(drilled_sql, dialect)

        return drilled_sql

    except Exception as e:
        log_agent_debug("LLM_DRILLDOWN_GENERATION_ERROR", {"error": str(e)})
        raise


def _is_range_filter_value(value: str) -> tuple:
    """
    Detect whether a filter value encodes a numeric range.

    Returns:
        (is_range: bool, low: int|float|None, high: int|float|None)

    Examples:
        '45-54'  → (True, 45, 54)
        '18-25'  → (True, 18, 25)
        '65+'    → (True, 65, None)   # open-ended upper bound
        '0-17'   → (True, 0, 17)
        'Male'   → (False, None, None)
        'Unknown'→ (False, None, None)
    """
    if not value or not isinstance(value, str):
        return (False, None, None)

    stripped = value.strip()

    # Open-ended: e.g. "65+"
    open_match = re.match(r"^(\d+)\+$", stripped)
    if open_match:
        try:
            return (True, int(open_match.group(1)), None)
        except ValueError:
            return (False, None, None)

    # Bounded range: e.g. "45-54", "18-25", "100-200"
    # Use a non-greedy match so numbers like "2025-01" (year-month) are NOT matched
    # Require both sides to be plain integers (no letters, no colons)
    bounded_match = re.match(r"^(\d+)\s*[-–]\s*(\d+)$", stripped)
    if bounded_match:
        try:
            low = int(bounded_match.group(1))
            high = int(bounded_match.group(2))
            # Sanity check: low <= high and the range is meaningful (> 0 spread)
            if low <= high:
                return (True, low, high)
        except ValueError:
            pass

    return (False, None, None)


async def _generate_range_drilldown_query_with_llm(
    original_sql: str,
    col: str,
    filter_value: str,
    low: int,
    high,  # int or None (open-ended)
    dialect: str,
) -> str:
    """
    Use the LLM to rewrite a bucketed/CASE-based SQL query so that it groups
    by individual raw values within the detected numeric range.

    For example, given a query that produces age_segment='45-54' as one
    aggregate row, this rewrites it to return one row per individual age
    (45, 46, 47 … 54) using the underlying raw numeric column (e.g. m.age).

    Args:
        original_sql:   The original SQL query (base_query, semicolons stripped).
        col:            The bucketed column name as it appears in results (e.g. 'age_segment').
        filter_value:   The filter chip value the user clicked  (e.g. '45-54').
        low:            Lower bound of the range (inclusive).
        high:           Upper bound of the range (inclusive), or None if open-ended.
        dialect:        Database dialect string ('mysql', 'postgresql', 'sqlite', …).

    Returns:
        A valid SQL string that can be executed directly.
    """
    range_clause = f"BETWEEN {low} AND {high}" if high is not None else f">= {low}"

    prompt = f"""You are an expert SQL analyst. A BI chart shows bucketed data using
a CASE expression (or similar) that maps raw numeric values into labelled
buckets such as '45-54', '18-25', '65+'. A user clicked the filter chip
"{filter_value}" which corresponds to raw values {range_clause}.

Your task: rewrite the original SQL so that instead of returning the single
aggregate row for the bucket "{filter_value}", it returns ONE ROW PER
INDIVIDUAL value of the underlying raw numeric column within the range
({range_clause}).

Original SQL:
{original_sql}

Requirements:
1. Identify the raw numeric column used inside the CASE/bucket expression for
   the column aliased as `{col}` (e.g. `m`.`age`, `age`, etc.).
2. Replace the CASE/bucket SELECT expression for `{col}` with the raw numeric
   column itself (keep the same alias `{col}` so the frontend column name
   stays consistent, e.g. `m`.`age` AS `{col}`).
3. Replace the GROUP BY CASE expression with the raw numeric column.
4. Add (or replace) the WHERE condition to restrict to only the rows in range:
   raw_column {range_clause}
5. Remove the ORDER BY CASE expression and replace with a simple
   ORDER BY raw_column ASC.
6. Remove the LIMIT clause entirely so all individual values are shown.
7. Keep all JOINs, other WHERE conditions, and aggregation functions
   (e.g. COUNT, SUM) exactly as they are.
8. Database dialect: {dialect}. Return ONLY the final SQL query — no markdown,
   no explanation.
"""
    try:
        llm = get_llm_lite()
        response = await llm.ainvoke(prompt)
        drilled_sql = _extract_sql_from_llm_response(response.content)

        # Same fail-closed read-only validation as the month drill-down path.
        _validate_generated_drilldown_sql(drilled_sql, dialect)

        return drilled_sql

    except Exception as e:
        log_agent_debug("LLM_RANGE_DRILLDOWN_GENERATION_ERROR", {"error": str(e)})
        raise


@router.post("/charts/filter", tags=["Charts"])
async def apply_chart_filter(
    req: ChartFilterRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Applies a single filter to an existing chart's SQL query and returns
    the filtered dataset. Used by both the main chat agent widget and
    dashboard widgets — the caller passes the original sql_query that was
    returned in the chart payload.

    SQL rewriting strategy: wrap the original query as a subquery and add a
    WHERE clause. This avoids parsing the original SQL.

      SELECT * FROM (<original_sql>) AS _filtered_q WHERE <col> = '<val>'

    For month filters the column may be a full date/timestamp — the WHERE
    clause uses the database's date-formatting function depending on dialect.
    """
    # 1. Resolve connection and check permissions
    stmt = select(Connection).where(Connection.id == req.connection_id)
    result = await db.execute(stmt)
    connection = result.scalar_one_or_none()
    if not connection:
        raise HTTPException(status_code=404, detail="Connection not found.")

    permission = await calculate_connection_permission(current_user, connection, db)
    if not permission:
        raise HTTPException(status_code=403, detail="Access denied.")

    # 3. Build the filtered SQL (subquery wrap)
    # Proxy connections always target a MySQL-compatible backend.
    is_proxy_connection = is_remote_query_proxy_connection(connection)
    dialect = "mysql" if is_proxy_connection else (connection.type or "").lower()
    col = req.filter_key
    val = req.filter_value

    # The base query comes from the client, and the filter column/value are
    # interpolated into the statement. Build the statement through the shared
    # validated builder: it rejects anything that is not a single read-only
    # query, rejects identifiers that are not plain column names, and escapes
    # the filter value so it cannot break out of its literal.
    base_query = req.sql_query.rstrip().rstrip(";")

    is_preformatted = False
    if (req.filter_type or "").strip().lower() == "month":
        # Check if the column appears to be pre-formatted by looking at the base query
        is_preformatted = bool(
            re.search(
                rf"DATE_FORMAT\([^)]+\)\s+AS\s+`?{re.escape(col)}`?",
                base_query,
                re.IGNORECASE,
            )
            or re.search(
                rf"TO_CHAR\([^)]+\)\s+AS\s+`?{re.escape(col)}`?",
                base_query,
                re.IGNORECASE,
            )
        )

    try:
        filtered_sql, col, val = build_chart_filter_statement(
            sql_query=req.sql_query,
            filter_key=req.filter_key,
            filter_value=req.filter_value,
            filter_type=req.filter_type,
            dialect=dialect,
            preformatted_month=is_preformatted,
        )
    except ChartFilterSqlError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    log_agent_debug(
        "CHART_FILTER_SQL",
        {
            "connection_id": req.connection_id,
            "filter_key": col,
            "filter_value": val,
            "filter_type": req.filter_type,
            "filtered_sql": filtered_sql,
        },
    )

    # 4. Execute against the connection pool (same pattern as main chat)
    try:
        if is_proxy_connection:
            # Tres DB — execute via remote HTTP proxy API
            data = await execute_remote_query(connection, filtered_sql)
        elif connection.type.lower() in {"excel", "gsheet"}:
            # DuckDB source
            data = await asyncio.to_thread(
                execute_duckdb_query,
                filtered_sql,
                source_from_connection(connection),
            )
        else:
            # Ensure pool exists
            if connection.id not in connection_pool.pools:
                connection_details = {
                    "type": connection.type,
                    "host": connection.host,
                    "port": connection.port,
                    "database": connection.database,
                    "username": connection.username,
                    "encrypted_password": connection.encrypted_password,
                }
                established = await connection_pool.establish_connection(
                    connection.id, connection_details
                )
                if not established:
                    raise HTTPException(
                        status_code=503, detail="Could not connect to data source."
                    )

            pool_info = connection_pool.pools.get(connection.id)
            if not pool_info:
                raise HTTPException(
                    status_code=503, detail="Connection pool unavailable."
                )

            db_engine = pool_info["pool"]

            def _execute_sync():
                with db_engine.connect() as conn:
                    result = conn.execute(text(filtered_sql))
                    cols = list(result.keys())
                    return [dict(zip(cols, row)) for row in result.fetchall()]

            data = await asyncio.to_thread(_execute_sync)

    except HTTPException:
        raise
    except Exception as exec_err:
        log_agent_debug("CHART_FILTER_EXEC_ERROR", {"error": str(exec_err)})
        raise HTTPException(status_code=400, detail=f"Filter query failed: {exec_err}")

    cleaned = convert_decimals_for_json(data)
    formatted = format_dates_in_data(cleaned)

    # Check if drill-down is needed (single row result on time-series chart)
    drilled_down = False
    original_granularity = None
    drilled_granularity = None
    time_range = None
    range_context = None

    log_agent_debug(
        "CHART_FILTER_CHECK_DRILLDOWN",
        {
            "row_count": len(formatted),
            "filter_type": req.filter_type,
            "filter_value": req.filter_value,
            "should_check_month": len(formatted) == 1 and req.filter_type == "month",
            "should_check_range": len(formatted) <= 1 and req.filter_type == "category",
        },
    )

    if len(formatted) == 1 and req.filter_type == "month":
        # Parse the original query to detect time granularity
        granularity_info = _parse_time_granularity(req.sql_query, req.filter_value)

        log_agent_debug("CHART_FILTER_GRANULARITY_INFO", granularity_info)

        if granularity_info["is_time_series"] and granularity_info["granularity"]:
            original_granularity = granularity_info["granularity"]
            next_granularity = _get_next_granularity(original_granularity)

            log_agent_debug(
                "CHART_FILTER_GRANULARITY_DECISION",
                {
                    "original": original_granularity,
                    "next": next_granularity,
                    "date_column": granularity_info.get("date_column"),
                },
            )

            if next_granularity and granularity_info["date_column"]:
                # Parse filter value to get date range
                date_range = _parse_filter_value_to_date_range(
                    req.filter_value, original_granularity
                )

                if date_range:
                    try:
                        # Use LLM to generate drill-down query
                        drilled_sql = await _generate_drilldown_query_with_llm(
                            base_query,
                            original_granularity,
                            next_granularity,
                            req.filter_value,
                            date_range,
                            dialect,
                        )

                        log_agent_debug(
                            "CHART_DRILL_DOWN",
                            {
                                "original_granularity": original_granularity,
                                "drilled_granularity": next_granularity,
                                "date_range": date_range,
                                "filter_value": req.filter_value,
                                "drilled_sql": drilled_sql,
                            },
                        )

                        # Execute drilled-down query
                        if is_proxy_connection:
                            drilled_data = await execute_remote_query(
                                connection, drilled_sql
                            )
                        elif connection.type.lower() in {"excel", "gsheet"}:
                            drilled_data = await asyncio.to_thread(
                                execute_duckdb_query,
                                drilled_sql,
                                source_from_connection(connection),
                            )
                        else:

                            def _execute_drilled_sync():
                                with db_engine.connect() as conn:
                                    result = conn.execute(text(drilled_sql))
                                    cols = list(result.keys())
                                    return [
                                        dict(zip(cols, row))
                                        for row in result.fetchall()
                                    ]

                            drilled_data = await asyncio.to_thread(
                                _execute_drilled_sync
                            )

                        # If drill-down returned multiple rows, use it
                        if len(drilled_data) > 1:
                            cleaned = convert_decimals_for_json(drilled_data)
                            formatted = format_dates_in_data(cleaned)
                            drilled_down = True
                            drilled_granularity = next_granularity
                            time_range = date_range

                            log_agent_debug(
                                "CHART_DRILL_DOWN_SUCCESS",
                                {
                                    "original_rows": 1,
                                    "drilled_rows": len(formatted),
                                    "granularity": f"{original_granularity} -> {next_granularity}",
                                },
                            )
                    except Exception as drill_err:
                        # If drill-down fails, fall back to original single-row result
                        log_agent_debug(
                            "CHART_DRILL_DOWN_FAILED",
                            {
                                "error": str(drill_err),
                                "fallback": "returning single row",
                            },
                        )

    elif len(formatted) <= 1 and req.filter_type == "category":
        # ---------------------------------------------------------------
        # Range drill-down for category filters with numeric range values.
        # e.g. clicking "45-54" should expand to one bar per age (45…54)
        # instead of a single aggregate bar for the whole bucket.
        # ---------------------------------------------------------------
        is_range, low, high = _is_range_filter_value(val)

        log_agent_debug(
            "CHART_RANGE_DRILLDOWN_CHECK",
            {
                "filter_value": val,
                "is_range": is_range,
                "low": low,
                "high": high,
            },
        )

        if is_range:
            try:
                range_drilled_sql = await _generate_range_drilldown_query_with_llm(
                    base_query,
                    col,
                    val,
                    low,
                    high,
                    dialect,
                )

                log_agent_debug(
                    "CHART_RANGE_DRILLDOWN_SQL",
                    {
                        "filter_value": val,
                        "low": low,
                        "high": high,
                        "drilled_sql": range_drilled_sql,
                    },
                )

                # Execute the rewritten query
                if is_proxy_connection:
                    range_drilled_data = await execute_remote_query(
                        connection, range_drilled_sql
                    )
                elif connection.type.lower() in {"excel", "gsheet"}:
                    range_drilled_data = await asyncio.to_thread(
                        execute_duckdb_query,
                        range_drilled_sql,
                        source_from_connection(connection),
                    )
                else:

                    def _execute_range_drilled_sync():
                        with db_engine.connect() as conn:
                            result = conn.execute(text(range_drilled_sql))
                            cols = list(result.keys())
                            return [dict(zip(cols, row)) for row in result.fetchall()]

                    range_drilled_data = await asyncio.to_thread(
                        _execute_range_drilled_sync
                    )

                # Only swap in the drilled data if we actually got a richer result
                if len(range_drilled_data) > 1:
                    cleaned = convert_decimals_for_json(range_drilled_data)
                    formatted = format_dates_in_data(cleaned)
                    drilled_down = True
                    drilled_granularity = "individual_values"
                    range_context = {
                        "column": col,
                        "filter_value": val,
                        "low": str(low),
                        "high": str(high) if high is not None else None,
                    }

                    log_agent_debug(
                        "CHART_RANGE_DRILLDOWN_SUCCESS",
                        {
                            "filter_value": val,
                            "original_rows": len(formatted) if not drilled_down else 1,
                            "drilled_rows": len(formatted),
                            "low": low,
                            "high": high,
                        },
                    )

            except Exception as range_drill_err:
                # Fall back silently to the original filtered result
                log_agent_debug(
                    "CHART_RANGE_DRILLDOWN_FAILED",
                    {
                        "filter_value": val,
                        "error": str(range_drill_err),
                        "fallback": "returning original filtered result",
                    },
                )

    return ChartFilterResponse(
        data=formatted,
        applied_filter={"field": col, "value": val},
        row_count=len(formatted),
        drilled_down=drilled_down,
        original_granularity=original_granularity,
        drilled_granularity=drilled_granularity,
        time_range=time_range,
        range_context=range_context,
    )


@router.post(
    "/dashboards/{dashboard_id}/assist/intent",
    response_model=IntentResponse,
    tags=["Dashboard AI Assistant"],
)
async def dashboard_ai_intent_classifier(
    dashboard_id: int,
    req_body: DashboardChatRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    has_pending_alert: bool = False,
    pending_alert_config: Optional[str] = None,
):
    """
    Quickly classifies the user's intent to determine if a modification is being requested.
    """
    # RBAC: Fetch dashboard and check permissions
    result = await db.execute(select(Dashboard).where(Dashboard.id == dashboard_id))
    dashboard = result.scalar_one_or_none()

    if not dashboard:
        raise HTTPException(status_code=404, detail="Dashboard not found")

    # Check permission
    permission = await calculate_effective_permission(current_user, dashboard, db)
    if not permission:
        raise HTTPException(
            status_code=403,
            detail="Access denied. You do not have permission to view this dashboard.",
        )

    # If called via HTTP endpoint (not internal function call), fetch pending alert from session
    if not has_pending_alert and not pending_alert_config:
        result = await db.execute(
            select(DashboardChatSession)
            .where(DashboardChatSession.dashboard_id == dashboard_id)
            .where(DashboardChatSession.user_id == current_user.id)
            .order_by(DashboardChatSession.created_at.desc())
        )
        session = result.scalar_one_or_none()
        if session and session.pending_alert_config:
            has_pending_alert = True
            pending_alert_config = session.pending_alert_config

    prompt_text = req_body.prompt

    classification_prompt = f"""
    You are an expert intent classifier for a Business Intelligence (BI) dashboard assistant.
    Analyze the user's request and classify its primary intent.

    You MUST respond with a single, minified JSON object containing two keys:
    - "intent": one of "creation", "modification", "information", or "create_alert"
    - "alert_intent": true or false

    Definitions:
    - "creation": The user wants to add or create a brand-new widget, chart, or visualization that does not currently exist. The request describes what they want built (e.g., "widget for X", "create me a Y", "show me Z as a chart"). These are fresh requests, not alterations to an existing widget.
    - "modification": The user wants to change, update, filter, sort, or remove an already-existing widget or its data. The request explicitly or implicitly references the current widget (e.g., "same but", "change it", "update this", "filter by"). Also includes changing chart refresh rate/interval for an existing widget.
    - "information": The user is asking a question, requesting a summary, or asking for an explanation of the data already present.
    - "create_alert": The user wants to set up an alert, get notified, be alerted, or monitor a metric threshold.
      Set "alert_intent" to true for this case, false otherwise.

    --- EXAMPLES ---
    User Request: "widget for top 5 client organizations"
    {{"intent": "creation", "alert_intent": false}}

    User Request: "create me a chart of sales by month"
    {{"intent": "creation", "alert_intent": false}}

    User Request: "same but for last week alone"
    {{"intent": "modification", "alert_intent": false}}

    User Request: "change this chart to a bar chart"
    {{"intent": "modification", "alert_intent": false}}

    User Request: "What is the total revenue shown on the main KPI?"
    {{"intent": "information", "alert_intent": false}}

    User Request: "Alert me when revenue drops below 50000."
    {{"intent": "create_alert", "alert_intent": true}}

    User Request: "Notify me if total orders exceed 1000."
    {{"intent": "create_alert", "alert_intent": true}}

    User Request: "Set up an alert on the sales widget when it goes above 200k."
    {{"intent": "create_alert", "alert_intent": true}}

    User Request: "Filter this chart for the North America region only."
    {{"intent": "modification", "alert_intent": false}}

    User Request: "Change the refresh rate to every 15 minutes."
    {{"intent": "modification", "alert_intent": false}}

    User Request: "Summarize the key insights from this dashboard."
    {{"intent": "information", "alert_intent": false}}
    --- END EXAMPLES ---

    Now, classify this user request:
    User Request: "{prompt_text}"
    """

    try:
        response = await get_llm_lite().ainvoke(classification_prompt)
        response_json = json.loads(response.content.strip())
        intent = response_json.get("intent", "information").lower()
        alert_intent = bool(response_json.get("alert_intent", False))

        is_modification = intent == "modification"

        # Override: if pending alert exists + modification request, user means alert, not widget
        if has_pending_alert and is_modification:
            is_modification = False

        return IntentResponse(is_modification=is_modification, alert_intent=alert_intent, prompt=prompt_text)

    except (json.JSONDecodeError, AttributeError) as e:
        logger.error(f"intent_classifier_error: {e}")
        log_error(f"Error parsing intent classification JSON: {e}", e)
        return IntentResponse(is_modification=False, alert_intent=False, prompt=prompt_text)


# Disabled — replaced by dashboard_ai.py (direct nlsql graph integration)
# @router.post(
#     "/dashboards/{dashboard_id}/assist/stream", tags=["Dashboard AI Assistant"]
# )
async def dashboard_ai_assistant_stream(
    dashboard_id: int,
    req_body: DashboardChatRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    is_retry: bool = Query(False, description="Set to true to activate retry logic."),
):
    """
    Handles conversational queries for a dashboard, streaming the agent's
    thought process and final response token-by-token.
    """
    wrapper_step_ref = [0]
    stream_context_ref = {"connection": None, "is_proxy_connection": False}

    async def event_generator():
        """This async generator produces the stream of events for the client."""
        step_counter = wrapper_step_ref[0]
        final_message_content = ""
        last_modifying_tool_output = None
        # Flag: respond_to_user tool captured the message — on_chain_end must not overwrite it
        respond_to_user_captured = False
        connection: Optional[Connection] = None
        is_proxy_connection = False
        schema_to_use: Optional[str] = None

        # Stages that are too verbose for production — silenced
        _SILENT_STAGES = {
            "stream_started", "sse_init_emitted", "dashboard_loaded",
            "dashboard_permission_ok", "connection_resolved", "connection_mode_detected",
            "proxy_langchain_ready", "sql_langchain_ready", "chat_session_ready",
            "deprecated_tables_resolved", "agent_attempt_started", "tool_start",
            "tool_end", "agent_retry_loop_complete", "assistant_message_saved",
            "final_event_emitted",
        }

        def _log_dashboard_step(stage: str, **extra: Any) -> None:
            payload = {
                "stage": stage,
                "dashboard_id": dashboard_id,
                "user_id": getattr(current_user, "id", None),
                "connection_id": getattr(connection, "id", None),
            }
            payload.update(extra)

            if stage in _SILENT_STAGES:
                return
            log_agent_debug("DASHBOARD_STREAM_STEP", payload)

        try:
            _log_dashboard_step("stream_started", prompt=req_body.prompt[:300])
            # STEP 1: GATHER CONTEXT & SETUP
            step_counter += 1
            wrapper_step_ref[0] = step_counter
            yield emit_thinking_event("intent_analyzer", "Analyzing dashboard query...", "Understanding Query", "investigation", "brain")
            _log_dashboard_step("sse_init_emitted")
            if await request.is_disconnected():
                _log_stream_cancellation(
                    stream_name="dashboard_assistant_stream",
                    current_user=current_user,
                    session_id=None,
                    question=req_body.prompt,
                )
                return

            # --- CONVERSATIONAL FAST-PATH ---
            # Skip if there's a pending alert config — short affirmations like "yes"
            # must reach the agent so it can call create_alert_for_widget.
            _has_pending_alert = False
            try:
                _session_check = await db.execute(
                    select(DashboardChatSession).where(
                        DashboardChatSession.dashboard_id == dashboard_id,
                        DashboardChatSession.user_id == current_user.id,
                    )
                )
                _session_check_row = _session_check.scalar_one_or_none()
                if _session_check_row and _session_check_row.pending_alert_config:
                    _has_pending_alert = True
            except Exception:
                pass

            is_conv, conv_response = await is_conversational_query(req_body.prompt)
            if is_conv and conv_response and not _has_pending_alert and not getattr(req_body, "resume_answer", None):
                # We need the session to save chat history, so we'll fetch/create session quickly
                # To keep it simple, we just stream the text back if it's purely conversational.
                # Actually, let's fetch the session quickly if possible.
                result = await db.execute(
                    select(DashboardChatSession).where(
                        DashboardChatSession.dashboard_id == dashboard_id,
                        DashboardChatSession.user_id == current_user.id,
                    )
                )
                session = result.scalar_one_or_none()
                if session:
                    db.add(
                        DashboardChatMessage(
                            session_id=session.id,
                            dashboard_id=dashboard_id,
                            message_type="user",
                            content=req_body.prompt,
                        )
                    )
                    db.add(
                        DashboardChatMessage(
                            session_id=session.id,
                            dashboard_id=dashboard_id,
                            message_type="assistant",
                            content=conv_response,
                        )
                    )
                    await db.commit()

                final_payload = DashboardChatResponse(
                    response_type="answer", content=conv_response
                ).model_dump()
                final_event = AgentStep(
                    step=step_counter + 1,
                    message="Complete",
                    is_final=True,
                    payload=final_payload,
                ).model_dump_json()
                yield f"data: {final_event}\n\n"
                return
            # --------------------------------

            result = await db.execute(
                select(Dashboard).where(Dashboard.id == dashboard_id)
            )
            dashboard = result.scalar_one_or_none()
            if not dashboard:
                raise HTTPException(status_code=404, detail="Dashboard not found.")
            dashboard_name = dashboard.name or f"Dashboard {dashboard_id}"
            dashboard_layout_snapshot = dashboard.layout_config
            _log_dashboard_step("dashboard_loaded")

            # Check permission
            permission = await calculate_effective_permission(
                current_user, dashboard, db
            )
            if not permission:
                raise HTTPException(status_code=403, detail="Access denied.")
            _log_dashboard_step("dashboard_permission_ok", permission=permission)

            connection_id_to_use = None

            # 1. Prioritize connection_id from the request
            if req_body.connection_id:
                connection_id_to_use = req_body.connection_id

            # 2. If not provided, fallback to inferring from existing widgets
            else:
                result = await db.execute(
                    select(Chart)
                    .join(DashboardWidget, Chart.id == DashboardWidget.chart_id)
                    .where(DashboardWidget.dashboard_id == dashboard_id)
                    .limit(1)
                )
                first_chart = result.scalar_one_or_none()
                if first_chart and first_chart.connection_id:
                    connection_id_to_use = first_chart.connection_id

            # 3. Final validation and error handling
            if not connection_id_to_use:
                # Find any connection the user has access to
                # We'll just check if there are any connections available for this user
                # but the prompt logic below will fail if none is found.
                stmt = select(Connection)
                result = await db.execute(stmt)
                all_conns = result.scalars().all()

                user_has_accessible = False
                for c in all_conns:
                    if await calculate_connection_permission(current_user, c, db):
                        user_has_accessible = True
                        break

                if user_has_accessible:
                    raise ValueError(
                        "This is a new dashboard. Please select a data source before adding a widget."
                    )
                else:
                    raise ValueError(
                        "No data sources found. Please create a new database connection first."
                    )

            result = await db.execute(
                select(Connection).where(Connection.id == connection_id_to_use)
            )
            orm_connection = result.scalar_one_or_none()
            if not orm_connection:
                raise ValueError(
                    f"Database connection with ID {connection_id_to_use} not found."
                )
            connection = _connection_runtime_view(orm_connection)
            _log_dashboard_step("connection_resolved")

            # RBAC: Verify user has permission for this connection
            # Dashboard users are allowed to use the connection context for AI queries
            conn_permission = await calculate_connection_permission(
                current_user, orm_connection, db
            )
            if not conn_permission and not permission:
                raise HTTPException(
                    status_code=403,
                    detail="Access denied to the specified database connection.",
                )

            is_proxy_connection = is_remote_query_proxy_connection(connection)
            stream_context_ref["connection"] = connection
            stream_context_ref["is_proxy_connection"] = is_proxy_connection
            schema_to_use = getattr(connection, "schema_name", None)
            _log_dashboard_step("connection_mode_detected", schema=schema_to_use)

            if is_proxy_connection:
                try:
                    (
                        langchain_db,
                        _proxy_tables,
                    ) = await _prepare_proxy_assistant_langchain_db(
                        db=db,
                        current_user=current_user,
                        connection=connection,
                        workflow_name="dashboard_ai_assistant",
                    )
                except TresProxyError as exc:
                    error_content = _tres_connection_failure_message(exc)
                    await _persist_agent_terminal_message(
                        db=db,
                        session_id=None,
                        content=error_content,
                    )
                    final_error_event = AgentStep(
                        step=step_counter + 1,
                        message="Complete",
                        is_final=True,
                        payload=_assistant_answer_payload(error_content),
                    ).model_dump_json()
                    yield f"data: {final_error_event}\n\n"
                    return
                _log_dashboard_step("proxy_langchain_ready")
            else:
                # Use cached table names to bypass introspection
                cached_table_names = None
                try:
                    pool_info = connection_pool.pools.get(connection.id)
                    if not pool_info:
                        connection_details = {
                            "type": connection.type,
                            "host": connection.host,
                            "port": connection.port,
                            "database": connection.database,
                            "username": connection.username,
                            "encrypted_password": connection.encrypted_password,
                        }
                        await connection_pool.establish_connection(
                            connection.id, connection_details
                        )
                        pool_info = connection_pool.pools.get(connection.id)

                    if pool_info:
                        db_engine = pool_info["pool"]
                        lookup_schema = (
                            schema_to_use
                            if connection.type.lower() == "postgresql" and schema_to_use
                            else (
                                "public"
                                if connection.type.lower() == "postgresql"
                                else None
                            )
                        )
                        table_lookup_db = await asyncio.to_thread(
                            SQLDatabase,
                            engine=db_engine,
                            schema=lookup_schema,
                            lazy_table_reflection=True,
                        )
                        cached_table_names = await get_cached_table_names(
                            connection.id,
                            table_lookup_db,
                            user_id=current_user.id,
                        )
                        if cached_table_names:
                            cached_table_names = (
                                await _resolve_effective_table_names_with_timeout(
                                    db=db,
                                    user=current_user,
                                    connection=connection,
                                    available_table_names=cached_table_names,
                                    timeout_seconds=8.0,
                                    context_label="DASHBOARD_INIT",
                                )
                            )
                            cached_table_names = await _sanitize_table_names_for_sql_db(
                                table_names=cached_table_names,
                                sql_db=table_lookup_db,
                                context_label="DASHBOARD_INIT",
                                connection_id=connection.id,
                                user_id=current_user.id,
                            )
                except Exception as e:
                    log_agent_debug(
                        f"Failed to load cached table names during dashboard init: {e}"
                    )
                    try:
                        await db.rollback()
                    except Exception:
                        pass

                langchain_db, error_msg = await ensure_connection_pool_and_langchain_db(
                    connection,
                    schema_to_use=schema_to_use,
                    include_tables=cached_table_names,
                    lazy_table_reflection=True,
                )
                if error_msg:
                    yield f"data: {_final_assistant_answer_event(step=step_counter + 1, content=error_msg)}\n\n"
                    return
                _log_dashboard_step(
                    "sql_langchain_ready",
                    cached_table_count=len(cached_table_names or []),
                )

            result = await db.execute(
                select(DashboardChatSession).where(
                    DashboardChatSession.dashboard_id == dashboard_id,
                    DashboardChatSession.user_id == current_user.id,
                )
            )
            session = result.scalar_one_or_none()
            if not session:
                session = DashboardChatSession(
                    dashboard_id=dashboard_id,
                    user_id=current_user.id,
                    session_name=f"Chat for Dashboard {dashboard_id}",
                )
                db.add(session)
                await db.commit()
                await db.refresh(session)
            dashboard_session_id = session.id
            resume_answer = getattr(req_body, "resume_answer", None)
            if resume_answer is not None and redis_manager.redis_client:
                redis_key = f"dash_resume_{dashboard_session_id}"
                await redis_manager.redis_client.setex(redis_key, 600, json.dumps(resume_answer))

            focus_widget_id = session.focus_widget_id
            _log_dashboard_step("chat_session_ready", session_id=session.id)

            if req_body.widget_id:
                session.focus_widget_id = req_body.widget_id
                await db.commit()
                focus_widget_id = req_body.widget_id

            async def create_dashboard_version_snapshot(triggering_prompt: str) -> None:
                """Persist a snapshot of the current dashboard state for undo/redo history."""
                result = await db.execute(
                    select(DashboardWidget).where(
                        DashboardWidget.dashboard_id == dashboard_id
                    )
                )
                current_widgets = result.scalars().all()

                widgets_snapshot_data = []
                for widget in current_widgets:
                    widgets_snapshot_data.append(
                        {
                            "id": widget.id,
                            "chart_id": widget.chart_id,
                            "widget_type": widget.widget_type,
                            "title": widget.title,
                            "position_x": widget.position_x,
                            "position_y": widget.position_y,
                            "width": widget.width,
                            "height": widget.height,
                            "widget_config": widget.widget_config,
                        }
                    )

                dashboard_version = DashboardVersion(
                    dashboard_id=dashboard_id,
                    layout_config_snapshot=dashboard_layout_snapshot,
                    widgets_snapshot=json.dumps(widgets_snapshot_data),
                    triggering_prompt=triggering_prompt,
                )
                db.add(dashboard_version)

            deprecated_tables: List[str] = []

            async def _build_dashboard_context_text() -> str:
                result = await db.execute(
                    select(DashboardWidget).where(
                        DashboardWidget.dashboard_id == dashboard_id
                    )
                )
                widgets = result.scalars().all()
                widget_context_list = []
                for widget in widgets:
                    sql_query = "No SQL query available."
                    data_sample = []
                    if widget.chart_id:
                        result = await db.execute(
                            select(Chart).where(Chart.id == widget.chart_id)
                        )
                        chart = result.scalar_one_or_none()
                        if chart and chart.sql_query:
                            sql_query = chart.sql_query
                        if chart and chart.chart_data:
                            try:
                                parsed = json.loads(chart.chart_data)
                                rows = parsed.get("data", [])
                                data_sample = rows[:5]
                            except (json.JSONDecodeError, TypeError):
                                pass
                    widget_context_list.append(
                        {
                            "widget_id": widget.id,
                            "title": widget.title,
                            "sql_query": sql_query,
                            "data_sample": data_sample,
                        }
                    )

                focus_widget_str = "No specific widget is in focus."
                if focus_widget_id:
                    result = await db.execute(
                        select(DashboardWidget).where(
                            DashboardWidget.id == focus_widget_id
                        )
                    )
                    focus_widget = result.scalar_one_or_none()
                    if focus_widget:
                        focus_widget_str = f"The user is focused on widget {focus_widget.id}: '{focus_widget.title}'."

                result = await db.execute(
                    select(DashboardChatMessage)
                    .where(DashboardChatMessage.session_id == dashboard_session_id)
                    .order_by(DashboardChatMessage.created_at.desc())
                    .limit(5)
                )
                history_models = result.scalars().all()
                chat_history_str = "\n".join(
                    [
                        f"{msg.message_type}: {msg.content}"
                        for msg in reversed(history_models)
                    ]
                )

                table_names = []
                if langchain_db:
                    table_names = await get_cached_table_names(
                        connection_id_to_use,
                        langchain_db,
                        user_id=current_user.id,
                    )
                    table_names = await _resolve_effective_table_names_with_timeout(
                        db=db,
                        user=current_user,
                        connection=connection,
                        available_table_names=table_names,
                        timeout_seconds=8.0,
                        context_label="DASHBOARD_CONTEXT",
                    )
                    table_names = await _sanitize_table_names_for_sql_db(
                        table_names=table_names,
                        sql_db=langchain_db,
                        context_label="DASHBOARD_CONTEXT",
                        connection_id=connection.id,
                        user_id=current_user.id,
                    )
                    table_names = filter_blocked_table_names(
                        table_names, deprecated_tables
                    )

                frontend_widget_hint = ""
                if req_body.widget_context:
                    frontend_widget_hint = f"\nFrontend Widget State (chart types, configs): {json.dumps(req_body.widget_context[:10])}"

                return f"""
                Dashboard Name: {dashboard_name}
                Focus Widget: {focus_widget_str}
                All Widgets on Dashboard: {json.dumps(widget_context_list)}
                Available Database Tables: {table_names}
                Recent Chat History:
                {chat_history_str}{frontend_widget_hint}
                """

            # STEP 2: DEFINE AGENT TOOLS
            @tool
            async def get_dashboard_context() -> str:
                """
                Retrieves the complete context for the dashboard, including widgets, focus, chat history, and available database table names.
                This tool MUST be called first in any reasoning chain.
                """
                return await _build_dashboard_context_text()

            @tool
            async def get_schema_for_tables(table_names: List[str]) -> str:
                """
                Fetches the detailed schema (columns, types, foreign keys) for a specific list of table names.
                Use this tool AFTER identifying relevant tables to get the information needed to write a new SQL query.
                """
                if not langchain_db:
                    return (
                        "Error: Database connection is not available to fetch schema."
                    )
                try:
                    table_names = filter_blocked_table_names(
                        table_names, deprecated_tables
                    )
                    if not table_names:
                        return "Error: Requested tables are deprecated/inactive per company documentation."
                    return await get_cached_table_schema(
                        connection_id_to_use,
                        table_names,
                        langchain_db,
                        user_id=current_user.id,
                    )
                except Exception as e:
                    return f"Error fetching schema: {e}"

            @tool
            async def modify_dashboard_widget(widget_id: int, sql_query: str) -> str:
                """
                Modifies an existing widget on the dashboard by updating its underlying SQL query and refreshing its data.
                """
                if permission not in ["edit", "delete"]:
                    return "Error: You do not have permission to modify widgets on this dashboard. You can only ask informational questions."
                blocked_tables = find_blocked_tables_in_sql(
                    sql_query, deprecated_tables
                )
                if blocked_tables:
                    return json.dumps(
                        {
                            "status": "error",
                            "message": _deprecated_tables_block_message(blocked_tables),
                        }
                    )

                try:
                    await create_dashboard_version_snapshot(
                        "AI assistant modified widget"
                    )
                    data = await _execute_sql_for_ai_workflow(
                        db=db,
                        current_user=current_user,
                        connection=connection,
                        sql_query=sql_query,
                        workflow_name="dashboard_ai_assistant.modify_dashboard_widget",
                        schema_to_use=schema_to_use,
                    )

                    if not data:
                        return json.dumps(
                            {
                                "status": "success",
                                "message": "FINAL: The query returned no data. As per safety rules, the widget update has been cancelled and no alternatives will be attempted.",
                            }
                        )

                    columns = list(data[0].keys()) if data else []
                    cleaned_data = convert_decimals_for_json(data)
                    suggestion, _ = await get_chart_suggestion(
                        get_llm(), req_body.prompt, columns, row_count=len(data)
                    )
                    if not suggestion:
                        suggestion = get_fallback_chart_suggestion(columns)
                    chart_type = suggestion.get("plot_type") or "chart"

                    _x_axis = suggestion.get("x_axis")
                    _y_axis = suggestion.get("y_axis")
                    chart_data_payload = {
                        "type": chart_type,
                        "x_axis": _x_axis,
                        "y_axis": _y_axis,
                        "x_axis_label": humanize_column(_x_axis) if _x_axis else None,
                        "y_axis_label": humanize_column(_y_axis) if _y_axis else None,
                        "data": cleaned_data,
                        "column_labels": {c: humanize_column(c) for c in columns},
                    }

                    # Get widget to update
                    result = await db.execute(
                        select(DashboardWidget).where(DashboardWidget.id == widget_id)
                    )
                    widget_to_update = result.scalar_one_or_none()
                    if not widget_to_update:
                        return json.dumps(
                            {
                                "status": "error",
                                "message": f"Widget ID {widget_id} not found.",
                            }
                        )

                    # Get chart to update
                    result = await db.execute(
                        select(Chart).where(Chart.id == widget_to_update.chart_id)
                    )
                    chart_to_update = result.scalar_one_or_none()
                    if not chart_to_update:
                        return json.dumps(
                            {
                                "status": "error",
                                "message": f"Chart for widget ID {widget_id} not found.",
                            }
                        )

                    chart_summary = await _generate_chart_summary_content(
                        question=req_body.prompt,
                        sql_query=sql_query,
                        chart_type=chart_type,
                        chart_title=widget_to_update.title
                        or chart_to_update.title
                        or "Updated widget",
                        columns=columns,
                        cleaned_data=cleaned_data,
                        fallback_content=f"I've updated widget '{widget_to_update.title}' with a {chart_type} chart.",
                        log_context="DASHBOARD",
                    )

                    # Update chart
                    chart_to_update.sql_query = sql_query
                    chart_to_update.chart_data = json.dumps(chart_data_payload)
                    chart_to_update.prompt = req_body.prompt
                    await db.commit()

                    await create_dashboard_log(
                        db, dashboard, current_user,
                        action="widget_ai_updated",
                        action_label=f"{current_user.username} updated widget \"{widget_to_update.title}\" using prompt \"{req_body.prompt}\"",
                        triggered_by="ai",
                        prompt=req_body.prompt,
                        after_state={"title": widget_to_update.title, "widget_type": widget_to_update.widget_type},
                    )
                    await db.commit()

                    return json.dumps(
                        {
                            "status": "success",
                            "action": "modified",
                            "widget_id": widget_id,
                            "chart_id": chart_to_update.id,
                            "summary": chart_summary,
                        }
                    )

                except Exception as e:
                    await db.rollback()
                    log_error("Error in modify_dashboard_widget tool", e)
                    if isinstance(e, TresProxyError):
                        log_tres_stdout(
                            "Dashboard assistant proxy query failed",
                            {
                                "workflow": "modify_dashboard_widget",
                                "connection_id": connection.id,
                                "user_id": current_user.id,
                                "error": str(e),
                            },
                        )
                        return json.dumps(
                            {
                                "status": "error",
                                "message": await _resolve_sql_execution_error_content(
                                    db=db,
                                    current_user=current_user,
                                    connection=connection,
                                    sql_query=sql_query,
                                    error=e,
                                    is_proxy_connection=True,
                                ),
                            }
                        )
                    error_detail = str(e.orig) if hasattr(e, "orig") else str(e)
                    return json.dumps(
                        {
                            "status": "error",
                            "message": f"Database query or update failed: {error_detail}",
                        }
                    )

            @tool
            async def add_new_widget_to_dashboard(
                new_title: str, sql_query: str
            ) -> str:
                """
                Adds a completely new widget to the dashboard by creating a new chart and executing a SQL query to populate it.
                """
                if permission not in ["edit", "delete"]:
                    return "Error: You do not have permission to add widgets to this dashboard. You can only ask informational questions."
                blocked_tables = find_blocked_tables_in_sql(
                    sql_query, deprecated_tables
                )
                if blocked_tables:
                    return json.dumps(
                        {
                            "status": "error",
                            "message": _deprecated_tables_block_message(blocked_tables),
                        }
                    )

                try:
                    await create_dashboard_version_snapshot("AI assistant added widget")
                    data = await _execute_sql_for_ai_workflow(
                        db=db,
                        current_user=current_user,
                        connection=connection,
                        sql_query=sql_query,
                        workflow_name="dashboard_ai_assistant.add_new_widget",
                        schema_to_use=schema_to_use,
                    )

                    if not data:
                        return json.dumps(
                            {
                                "status": "success",
                                "message": "FINAL: The query returned no data. As per safety rules, no new widget will be created and no alternatives will be attempted.",
                            }
                        )

                    columns = list(data[0].keys()) if data else []
                    cleaned_data = convert_decimals_for_json(data)
                    suggestion, _ = await get_chart_suggestion(
                        get_llm(), req_body.prompt, columns, row_count=len(data)
                    )
                    if not suggestion:
                        suggestion = get_fallback_chart_suggestion(columns)
                    chart_type = suggestion.get("plot_type") or "chart"

                    _x_axis = suggestion.get("x_axis")
                    _y_axis = suggestion.get("y_axis")
                    chart_data_payload = {
                        "type": chart_type,
                        "x_axis": _x_axis,
                        "y_axis": _y_axis,
                        "x_axis_label": humanize_column(_x_axis) if _x_axis else None,
                        "y_axis_label": humanize_column(_y_axis) if _y_axis else None,
                        "data": cleaned_data,
                        "column_labels": {c: humanize_column(c) for c in columns},
                    }

                    chart_summary = await _generate_chart_summary_content(
                        question=req_body.prompt,
                        sql_query=sql_query,
                        chart_type=chart_type,
                        chart_title=new_title,
                        columns=columns,
                        cleaned_data=cleaned_data,
                        fallback_content=f"I've created a new {chart_type} chart: {new_title}.",
                        log_context="DASHBOARD",
                    )

                    # Create the chart in manual mode. Alerts or an explicit refresh
                    # interval opt it into scheduled refresh later.
                    new_chart = Chart(
                        user_id=current_user.id,
                        connection_id=connection.id,
                        prompt=req_body.prompt,
                        chart_type=chart_type,
                        chart_data=json.dumps(chart_data_payload),
                        title=new_title,
                        sql_query=sql_query,
                    )
                    db.add(new_chart)
                    await db.flush()

                    # Calculate position to avoid overlap
                    # Find the bottom-most widget
                    result = await db.execute(
                        select(DashboardWidget).where(
                            DashboardWidget.dashboard_id == dashboard_id
                        )
                    )
                    existing_widgets = result.scalars().all()

                    # Determine smart placement via LLM
                    placement = await suggest_widget_placement(
                        existing_widgets=list(existing_widgets),
                        chart_type=chart_type,
                        title=new_title,
                        canvas_layout=req_body.canvas_layout,
                        data_point_count=len(cleaned_data) if isinstance(cleaned_data, list) else None,
                    )
                    logger.info(
                        "[PLACEMENT] dashboard_ai_assistant_stream auto-placement: dashboard_id=%s title=%r type=%s x=%s y=%s w=%s h=%s existing_widgets=%s",
                        dashboard_id,
                        new_title,
                        chart_type,
                        placement["x"],
                        placement["y"],
                        placement["w"],
                        placement["h"],
                        len(existing_widgets),
                    )

                    # Generate filter chips for this chart
                    available_filters = await generate_filters_for_chart(
                        columns, cleaned_data, sql_query
                    )

                    # Create widget_config with sql_query and available_filters
                    _wc_x = suggestion.get("x_axis")
                    _wc_y = suggestion.get("y_axis")
                    widget_config = {
                        "x_axis": _wc_x,
                        "y_axis": _wc_y,
                        "x_axis_label": humanize_column(_wc_x) if _wc_x else None,
                        "y_axis_label": humanize_column(_wc_y) if _wc_y else None,
                        "column_labels": {c: humanize_column(c) for c in columns},
                        "sql_query": sql_query,
                        "available_filters": available_filters,
                        "active_filters": {},
                    }

                    # Create new widget
                    new_widget = DashboardWidget(
                        dashboard_id=dashboard_id,
                        chart_id=new_chart.id,
                        widget_type="chart",
                        title=new_title,
                        position_x=float(placement["x"]),
                        position_y=float(placement["y"]),
                        width=float(placement["w"]),
                        height=float(placement["h"]),
                        widget_config=json.dumps(widget_config),
                    )
                    db.add(new_widget)
                    await db.commit()
                    await db.refresh(new_widget)

                    await create_dashboard_log(
                        db, dashboard, current_user,
                        action="widget_added",
                        action_label=f"{current_user.username} created widget \"{new_title}\" using prompt \"{req_body.prompt}\"",
                        triggered_by="ai",
                        prompt=req_body.prompt,
                        after_state={"title": new_title, "widget_type": "chart"},
                    )
                    await db.commit()

                    return json.dumps(
                        {
                            "status": "success",
                            "action": "added",
                            "widget_id": new_widget.id,
                            "chart_id": new_chart.id,
                            "summary": chart_summary,
                        }
                    )

                except Exception as e:
                    await db.rollback()
                    log_error("Error in add_new_widget_to_dashboard tool", e)
                    if isinstance(e, TresProxyError):
                        log_tres_stdout(
                            "Dashboard assistant proxy query failed",
                            {
                                "workflow": "add_new_widget_to_dashboard",
                                "connection_id": connection.id,
                                "user_id": current_user.id,
                                "error": str(e),
                            },
                        )
                        return json.dumps(
                            {
                                "status": "error",
                                "message": await _resolve_sql_execution_error_content(
                                    db=db,
                                    current_user=current_user,
                                    connection=connection,
                                    sql_query=sql_query,
                                    error=e,
                                    is_proxy_connection=True,
                                ),
                            }
                        )
                    error_detail = str(e.orig) if hasattr(e, "orig") else str(e)
                    return json.dumps(
                        {
                            "status": "error",
                            "message": f"Database query or update failed: {error_detail}",
                        }
                    )

            @tool
            async def set_focus_on_widget(widget_title: str) -> str:
                """
                Finds a widget by title and sets it as the focus. Use when the user refers to a widget by name that is not already in focus.
                """
                nonlocal focus_widget_id
                result = await db.execute(
                    select(DashboardWidget).where(
                        DashboardWidget.dashboard_id == dashboard_id,
                        DashboardWidget.title.ilike(f"%{widget_title}%"),
                    )
                )
                target_widget = result.scalar_one_or_none()
                if not target_widget:
                    result = await db.execute(
                        select(DashboardWidget).where(
                            DashboardWidget.dashboard_id == dashboard_id
                        )
                    )
                    all_titles = [w.title for w in result.scalars().all()]
                    return f"Error: Could not find a widget with the title '{widget_title}'. Available widgets are: {all_titles}"
                session.focus_widget_id = target_widget.id
                await db.commit()
                focus_widget_id = target_widget.id
                return f"Success: Focus has been set to widget ID {target_widget.id}: '{target_widget.title}'."

            @tool
            async def answer_question_from_dashboard(question: str) -> str:
                """
                Answers a question based ONLY on the data and widgets currently visible on the dashboard.
                Use this for informational questions like "What is the total value?" or "Summarize the dashboard" if the data to answer is already present.
                Do not use this to fetch new data from the database.
                """
                context_str = await _build_dashboard_context_text()
                prompt = f"""You are an AI assistant looking at a dashboard. Based *only* on the following dashboard context, provide a concise and helpful answer to the user's question.
                **Dashboard Context:**
                {context_str}

                **User's Question:**
                {question}

                **Your Answer:**
                """
                response = await get_llm().ainvoke(prompt)
                content = response.content
                if isinstance(content, list):
                    for block in content:
                        if getattr(block, "get", None) and block.get("type") == "text":
                            return block.get("text", "").strip()
                        elif isinstance(block, str):
                            return block.strip()
                    return ""
                return content.strip()

            @tool
            async def ask_user_for_clarification(question: str) -> str:
                """Asks the user a clarifying question if their request is ambiguous or lacks information."""
                return question

            @tool
            async def respond_to_user(message: str) -> str:
                """
                Use this tool ONLY for greetings, casual conversation, or simple questions that do NOT require any dashboard data or database queries.
                Examples: "Hello!", "Hi there!", "How can I help you today?".
                Do NOT use this for any data-related request.
                """
                return message

            @tool
            async def preview_alert_config(
                widget_id: int,
                widget_title: str,
                operator: str,
                threshold: float,
                alert_name: str,
                cooldown_seconds: int = 300,
                send_email: bool = False,
                additional_recipients: str = "",
            ) -> str:
                """
                Shows the user a plain-text preview of the alert that will be created,
                including the current widget value and whether it would trigger now.
                Saves the config to the session so the user can confirm.
                ALWAYS call this before create_alert_for_widget.
                
                Args:
                    additional_recipients: Comma-separated email addresses to add as recipients
                """
                from utils.validation import extract_emails_from_text
                
                log_agent_debug("[Alert req] Agent resolved alert intent — building preview", {
                    "dashboard_id": dashboard_id,
                    "user_id": current_user.id,
                    "widget_id": widget_id,
                    "widget_title": widget_title,
                    "operator": operator,
                    "threshold": threshold,
                    "alert_name": alert_name,
                    "cooldown_seconds": cooldown_seconds,
                    "send_email": send_email,
                    "additional_recipients": additional_recipients,
                    "prompt": req_body.prompt[:200],
                })
                
                # Extract emails from additional_recipients parameter
                recipient_emails = []
                if additional_recipients:
                    recipient_emails = extract_emails_from_text(additional_recipients)
                
                # Read current widget value from Redis, fall back to chart_data last row
                current_value: Optional[float] = None
                would_trigger_now: Optional[bool] = None
                try:
                    val_key = f"widget:value:{widget_id}"
                    raw = await redis_manager.redis_client.get(val_key) if redis_manager.redis_client else None
                    if raw is not None:
                        current_value = float(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
                    else:
                        result = await db.execute(
                            select(Chart)
                            .join(DashboardWidget, Chart.id == DashboardWidget.chart_id)
                            .where(DashboardWidget.id == widget_id)
                            .limit(1)
                        )
                        chart = result.scalar_one_or_none()
                        if chart and chart.chart_data:
                            try:
                                cd = json.loads(chart.chart_data) if isinstance(chart.chart_data, str) else chart.chart_data
                                rows = cd.get("data", [])
                                if rows:
                                    for v in rows[-1].values():
                                        try:
                                            current_value = float(v)
                                            break
                                        except (TypeError, ValueError):
                                            continue
                            except Exception:
                                pass
                except Exception:
                    pass

                if current_value is not None:
                    ops = {">": current_value > threshold, "<": current_value < threshold,
                           ">=": current_value >= threshold, "<=": current_value <= threshold,
                           "==": current_value == threshold}
                    would_trigger_now = ops.get(operator, False)

                # Get owner's notification emails
                owner_emails = current_user.get_notification_emails() if current_user else []
                
                # Combine owner emails with additional recipients (no duplicates)
                all_recipients = list(set(owner_emails + recipient_emails))
                all_recipients.sort()

                # Persist pending config to session for confirmation turn
                pending = {
                    "widget_id": widget_id,
                    "widget_title": widget_title,
                    "operator": operator,
                    "threshold": threshold,
                    "alert_name": alert_name,
                    "cooldown_seconds": cooldown_seconds,
                    "send_email": send_email,
                    "recipient_emails": recipient_emails,
                }
                session.pending_alert_config = json.dumps(pending)
                await db.commit()

                log_agent_debug("[Alert preview] Pending config saved to session", {
                    "dashboard_id": dashboard_id,
                    "user_id": current_user.id,
                    "session_id": session.id,
                    "widget_id": widget_id,
                    "widget_title": widget_title,
                    "operator": operator,
                    "threshold": threshold,
                    "cooldown_seconds": cooldown_seconds,
                    "send_email": send_email,
                    "owner_emails": owner_emails,
                    "additional_recipients": recipient_emails,
                    "all_recipients": all_recipients,
                    "current_value": current_value,
                    "would_trigger_now": would_trigger_now,
                    "saved_to": "dashboard_chat_sessions.pending_alert_config",
                })

                # Build conversational preview text
                op_label = {"<": "drops below", ">": "goes above", "<=": "drops to or below",
                            ">=": "rises to or above", "==": "equals"}.get(operator, operator)

                current_note = ""
                if current_value is not None:
                    fmt_val = f"{current_value:,.0f}"
                    if would_trigger_now:
                        current_note = f" — the current value is **{fmt_val}**, so this would trigger right now"
                    else:
                        current_note = f" — the current value is **{fmt_val}**, so it won't trigger yet"

                cooldown_label = f"{cooldown_seconds // 60} minutes" if cooldown_seconds >= 60 else f"{cooldown_seconds} seconds"
                email_status = "on" if send_email else "off"
                
                # Build recipient list text
                recipients_text = ""
                if send_email and all_recipients:
                    recipients_text = f" Will send to: {', '.join(all_recipients)}."

                # Build simple preview text
                op_label = {"<": "drops below", ">": "goes above", "<=": "drops to or below",
                            ">=": "rises to or above", "==": "equals"}.get(operator, operator)

                current_note = ""
                if current_value is not None:
                    fmt_val = f"{current_value:,.0f}"
                    if would_trigger_now:
                        current_note = f" (current: **{fmt_val}**, triggers now)"
                    else:
                        current_note = f" (current: **{fmt_val}**, won't trigger yet)"

                cooldown_label = f"{cooldown_seconds // 60}m" if cooldown_seconds >= 60 else f"{cooldown_seconds}s"
                email_status = "on" if send_email else "off"
                recipients_text = f" → {', '.join(all_recipients)}" if (send_email and all_recipients) else ""

                preview_text = (
                    f"Alert: **{widget_title}** triggers when value {op_label} **{threshold}**{current_note}. "
                    f"Cooldown: {cooldown_label} (default 5m), Emails: {email_status} (default off){recipients_text}. Reply yes to create."
                )
                return preview_text

            @tool
            async def create_alert_for_widget(confirmed: bool = True) -> str:
                """
                Creates the alert using the pending config saved by preview_alert_config.
                Only call this after the user has confirmed with yes/confirm/ok.
                Pass confirmed=False to cancel.
                """
                if not confirmed:
                    log_agent_debug("[Alert confirm] User cancelled — clearing pending config", {
                        "dashboard_id": dashboard_id,
                        "user_id": current_user.id,
                        "session_id": session.id,
                        "cleared_from": "dashboard_chat_sessions.pending_alert_config",
                    })
                    session.pending_alert_config = None
                    await db.commit()
                    return "Alert creation cancelled. Let me know if you'd like to set up a different alert."

                if not session.pending_alert_config:
                    return "No pending alert found. Please describe the alert you want to create first."

                try:
                    pending = json.loads(session.pending_alert_config)
                except Exception:
                    return "Something went wrong with the pending alert config. Please try again."

                log_agent_debug("[Alert confirm] User confirmed — creating alert", {
                    "dashboard_id": dashboard_id,
                    "user_id": current_user.id,
                    "session_id": session.id,
                    "widget_id": pending.get("widget_id"),
                    "widget_title": pending.get("widget_title"),
                    "operator": pending.get("operator"),
                    "threshold": pending.get("threshold"),
                    "alert_name": pending.get("alert_name"),
                    "cooldown_seconds": pending.get("cooldown_seconds"),
                    "send_email": pending.get("send_email"),
                    "read_from": "dashboard_chat_sessions.pending_alert_config",
                    "writing_to": "alert_definitions + Redis alert:config:{id}",
                })

                from routers.alerts import create_alerts
                from schemas import AlertCreate
                from fastapi import BackgroundTasks as _BackgroundTasks

                try:
                    alert_data = AlertCreate(
                        widget_id=pending["widget_id"],
                        operator=pending["operator"],
                        threshold=float(pending["threshold"]),
                        cooldown_seconds=int(pending.get("cooldown_seconds", 300)),
                        name=pending["alert_name"],
                        email_enabled=1 if pending.get("send_email") else 0,
                    )
                    result = await create_alerts(
                        alert_data=alert_data,
                        background_tasks=_BackgroundTasks(),
                        db=db,
                        current_user=current_user,
                    )
                    
                    # Store additional recipient emails if provided
                    # IMPORTANT: Must be done AFTER create_alerts but we need to re-sync to Redis
                    recipient_emails = pending.get("recipient_emails", [])
                    if recipient_emails:
                        result.set_recipient_emails(recipient_emails)
                        await db.commit()
                        # Re-sync to Redis with updated recipients
                        from services.alert_service import sync_alert_to_redis
                        await sync_alert_to_redis(result)
                    
                    session.pending_alert_config = None
                    await db.commit()

                    # Get all recipients for the confirmation message
                    all_recipients = result.get_all_recipient_emails()
                    recipients_text = ""
                    if result.send_email and all_recipients:
                        recipients_text = f" Will send to: {', '.join(all_recipients)}."

                    log_agent_debug("[Alert confirm] Alert created successfully", {
                        "alert_id": result.id,
                        "alert_name": result.alert_name,
                        "widget_id": result.widget_id,
                        "widget_title": pending.get("widget_title"),
                        "operator": result.operator,
                        "threshold": result.threshold,
                        "cooldown_seconds": result.cooldown_seconds,
                        "send_email": bool(result.send_email),
                        "all_recipients": all_recipients,
                        "is_high_priority": True,
                        "saved_to": "alert_definitions",
                        "synced_to": "Redis alert:config:{id} + widget:alerts:{widget_id}",
                        "refresh_triggered": True,
                        "pending_config_cleared": True,
                    })

                    op_label = {"<": "drops below", ">": "goes above", "<=": "drops to or below",
                                ">=": "rises to or above", "==": "equals"}.get(result.operator, result.operator)
                    cooldown_label = f"{result.cooldown_seconds // 60} minutes" if result.cooldown_seconds >= 60 else f"{result.cooldown_seconds} seconds"
                    email_status = "on" if result.send_email else "off"
                    return (
                        f"Alert created on **{pending['widget_title']}** — you'll be notified when the value {op_label} **{result.threshold}**.{recipients_text} "
                        f"Cooldown: {cooldown_label} (default, adjustable), Email notifications: {email_status} (default, adjustable)."
                    )
                except HTTPException as e:
                    log_agent_debug("[Alert confirm] HTTPException during alert creation", {
                        "status_code": e.status_code, "detail": e.detail,
                        "widget_id": pending.get("widget_id"),
                    })
                    return f"Couldn't create the alert: {e.detail}"
                except Exception as e:
                    log_error("Error in create_alert_for_widget tool", e)
                    return f"Couldn't create the alert: {e}"

            @tool
            async def generate_sql_for_dashboard_widget(query: str) -> str:
                """
                Generates a high-quality SQL query using the nlsql agent graph.
                Use this tool whenever you need to generate, modify, or get a valid SQL query
                for adding or modifying widgets on this dashboard.

                Args:
                    query: The description of the query or data/metrics requested.
                """
                from services.cache import redis_manager
                redis_key = f"dash_resume_{dashboard_session_id}"
                pending_answer = None
                if redis_manager.redis_client:
                    pending_raw = await redis_manager.redis_client.get(redis_key)
                    if pending_raw:
                        pending_answer = json.loads(pending_raw)
                        await redis_manager.redis_client.delete(redis_key)

                thread_id = f"dash_sql_{dashboard_session_id}"
                config = {"configurable": {"thread_id": thread_id, "db": db, "is_admin": current_user.is_admin()}}

                logger.info("[generate_sql_for_dashboard_widget] ▶️  TOOL INVOKED: query=%r session_id=%s pending_answer=%r",
                            query[:100], dashboard_session_id, pending_answer is not None)

                from nlsql.graph import get_graph
                graph = get_graph()

                # Resuming from checkpoint vs fresh query
                if pending_answer is not None:
                    # Resume from interrupt with user's answer (same pattern as main NL-SQL endpoint)
                    logger.info("[generate_sql_for_dashboard_widget] ── RESUME MODE ── thread_id=%s pending_answer=%r",
                                config.get("configurable", {}).get("thread_id"),
                                str(pending_answer)[:200] if isinstance(pending_answer, str) else pending_answer)
                    # Command(resume=...) tells LangGraph to:
                    # 1. Load checkpoint using thread_id
                    # 2. Resume from interrupt point
                    # 3. Return pending_answer from interrupt() call in planner
                    graph_input = Command(resume=pending_answer)
                    logger.info("[generate_sql_for_dashboard_widget] Created Command(resume=...) for checkpoint resumption")
                else:
                    logger.info("[generate_sql_for_dashboard_widget] 🔄 FRESH QUERY MODE: starting graph with initial state")
                    from services.feedback_rules import get_relevant_rules
                    rules = await get_relevant_rules(
                        query, current_user.company_id, connection.id, db=db
                    )
                    graph_input = {
                        "query": query,
                        "connection_id": str(connection.id),
                        "user_id": str(current_user.id),
                        "user_name": (current_user.name or current_user.username or "").strip(),
                        "company_code": current_user.company_id,
                        "db_type": (connection.type or "mysql").lower(),
                        "chat_history": [],
                        "db_session_id": dashboard_session_id,
                        "available_tables": cached_table_names or [],
                        "sql_only": True,
                        "bypass_interrupts": False,
                        "is_dashboard_assist": True,
                        "feedback_rules": rules or [],
                        "replan_count": 0,
                        "sql_retry_count": 0,
                        "reflection_count": 0,
                        "planner_clarification_count": 0,
                    }

                try:
                    # Fresh query: ainvoke(state_dict) creates checkpoint
                    # Resume: ainvoke(Command(resume=...)) loads checkpoint and continues from interrupt
                    logger.info("[generate_sql_for_dashboard_widget] Invoking graph with input type: %s", type(graph_input).__name__)
                    await graph.ainvoke(graph_input, config=config)
                    logger.info("[generate_sql_for_dashboard_widget] Graph invocation completed successfully")
                except Exception as e:
                    # Check if the exception represents or co-occurs with a graph interrupt
                    logger.warning("[generate_sql_for_dashboard_widget] Graph invocation raised exception: %s", e, exc_info=True)
                    logger.info("[generate_sql_for_dashboard_widget] Checking graph state at thread_id=%s",
                                config.get("configurable", {}).get("thread_id"))
                    snapshot = graph.get_state(config)
                    logger.info("[generate_sql_for_dashboard_widget] Checkpoint snapshot: values=%s, next=%s",
                                list((snapshot.values or {}).keys()) if hasattr(snapshot, 'values') else 'N/A',
                                snapshot.next if hasattr(snapshot, 'next') else 'N/A')
                    interrupt_payload = None
                    for task in (getattr(snapshot, "tasks", None) or []):
                        for intr in (getattr(task, "interrupts", None) or []):
                            interrupt_payload = getattr(intr, "value", None) or intr
                            break
                        if interrupt_payload:
                            break
                    if interrupt_payload:
                        p = interrupt_payload if isinstance(interrupt_payload, dict) else {"raw": str(interrupt_payload)}
                        q = p.get("question") or p.get("markdown") or "Could you clarify?"
                        is_resume = pending_answer is not None
                        logger.warning("[generate_sql_for_dashboard_widget] ⚠️ INTERRUPT DETECTED (resume=%s) source=%s question=%s",
                                      is_resume, p.get("source", "unknown"), q[:100])
                        raise DashboardGraphInterrupt(
                            question=q,
                            options=p.get("options", []),
                            source=p.get("source", "planner"),
                            session_id=dashboard_session_id,
                            payload=p
                        )
                    logger.error("[generate_sql_for_dashboard_widget] Graph error: %s", e)
                    return f"Error: {e}"

                # Check for post-invocation interrupts (shouldn't happen if ainvoke completes)
                snapshot = graph.get_state(config)
                interrupt_payload = None
                for task in (getattr(snapshot, "tasks", None) or []):
                    for intr in (getattr(task, "interrupts", None) or []):
                        interrupt_payload = getattr(intr, "value", None) or intr
                        break
                    if interrupt_payload:
                        break

                if interrupt_payload:
                    p = interrupt_payload if isinstance(interrupt_payload, dict) else {"raw": str(interrupt_payload)}
                    q = p.get("question") or p.get("markdown") or "Could you clarify?"
                    logger.info("[generate_sql_for_dashboard_widget] Found post-invocation interrupt: %s", q)
                    raise DashboardGraphInterrupt(
                        question=q,
                        options=p.get("options", []),
                        source=p.get("source", "planner"),
                        session_id=dashboard_session_id,
                        payload=p
                    )

                final_values = getattr(snapshot, "values", {}) or {}
                generated_sql = final_values.get("generated_sql", "")
                if not generated_sql:
                    raise ValueError("Graph execution did not produce a generated SQL query.")
                logger.info("[generate_sql_for_dashboard_widget] ✅ SUCCESS: Generated SQL length=%d, returning to agent",
                            len(generated_sql))
                logger.debug("[generate_sql_for_dashboard_widget] SQL preview: %s...", generated_sql[:100])
                return generated_sql

            @tool
            async def change_chart_refresh_rate(widget_id: int, interval_minutes: int) -> str:
                """
                Changes the data refresh interval for the chart backing a specific widget.
                Use when the user asks to change how often a widget's data refreshes.
                The minimum interval is 1 minute.

                Args:
                    widget_id: The ID of the dashboard widget whose chart refresh rate should change.
                    interval_minutes: How often to refresh the data, in minutes (minimum 1).
                """
                from models import DashboardWidget, Chart
                from sqlalchemy.orm import selectinload as _sil

                if interval_minutes < 1:
                    interval_minutes = 1

                # Fetch widget + chart
                w_stmt = (
                    select(DashboardWidget)
                    .options(_sil(DashboardWidget.chart), _sil(DashboardWidget.dashboard))
                    .where(DashboardWidget.id == widget_id)
                )
                w_result = await db.execute(w_stmt)
                widget = w_result.scalar_one_or_none()

                if not widget:
                    return f"Widget {widget_id} not found."

                permission = await calculate_effective_permission(current_user, widget.dashboard, db)
                if permission not in ["edit", "delete"]:
                    return "You don't have permission to change the refresh rate for this widget."

                chart = widget.chart
                if not chart:
                    return "This widget is not linked to a chart."

                old_interval = chart.refresh_interval_minutes
                chart.refresh_interval_minutes = interval_minutes
                await db.commit()

                await create_dashboard_log(
                    db, widget.dashboard, current_user,
                    action="widget_refresh_interval_set",
                    action_label=f"{current_user.username} set widget \"{widget.title}\" refresh to {interval_minutes} min using prompt \"{req_body.prompt}\"",
                    triggered_by="ai",
                    prompt=req_body.prompt,
                    before_state={"refresh_interval_minutes": old_interval},
                    after_state={"refresh_interval_minutes": interval_minutes},
                )
                await db.commit()

                old_label = f"{old_interval} minute(s)" if old_interval else "manual"
                print(f"[REFRESH_RATE] Chart {chart.id} refresh_interval_minutes changed {old_interval} → {interval_minutes} by user {current_user.id}")
                return (
                    f"Done. **{chart.title or 'Chart'}** will now refresh every **{interval_minutes} minute(s)** "
                    f"(was {old_label}). New data will appear within the next cycle."
                )

            # 3. CONFIGURE AND CREATE AGENT
            tools = [
                get_dashboard_context,
                get_schema_for_tables,
                modify_dashboard_widget,
                add_new_widget_to_dashboard,
                generate_sql_for_dashboard_widget,
                set_focus_on_widget,
                answer_question_from_dashboard,
                ask_user_for_clarification,
                respond_to_user,
                preview_alert_config,
                create_alert_for_widget,
                change_chart_refresh_rate,
            ]

            dialect = langchain_db.dialect.lower()
            dialect_specific_rules = ""
            if dialect == "postgresql":
                dialect_specific_rules = """
                        1. **MANDATORY QUOTING**: This is a case-sensitive PostgreSQL database. You MUST enclose every table and column name in double quotes (`"`). This is critical for correctness, especially for mixed-case names like `"createdAt"` or `"rabbitData"`.
                        **Example**: `SELECT "ProductID", "finalPrice" FROM "faba_order_orders"`

                        2. **DATE/TIME CASTING**: All date and timestamp columns like `"createdAt"` or `"updatedAt"` are stored as TEXT. You MUST explicitly cast them to a `timestamp` or `date` for comparisons.
                        **Example (Timestamp)**: `WHERE "createdAt"::timestamp >= NOW() - INTERVAL '30 days'`
                        **Example (Date)**: `WHERE "createdAt"::date = CURRENT_DATE`

                        3. **JSON ARRAY HANDLING**: When querying inside a `JSONB` array (e.g., an `items` column), you MUST use a `LATERAL` join to un-nest the array in the `FROM` clause. Do not add a comma before `LATERAL`.
                        **Correct Example**: `FROM "faba_order_orders" AS o, LATERAL jsonb_array_elements(o."items") AS item_data`

                        4. **TIME EXTRACTION**: To extract only the time from a TEXT column containing a full timestamp, you MUST use a two-step cast: `::timestamp::time`. A direct cast to `::time` will fail.
                        **Example**: `SELECT "createdAt"::timestamp::time FROM "some_table"`
                """
            elif dialect == "mysql":
                dialect_specific_rules = """
                    - **MANDATORY QUOTING**: This is a MySQL database. You MUST enclose every table and column name in backticks (`` ` ``).
                """
            else:
                dialect_specific_rules = f"""
                    - **QUOTING**: This is a {dialect} database. Do NOT use MySQL-style backticks. Use double quotes for identifiers that require quoting, or no quoting for simple lowercase names.
                    **Example**: `SELECT source, SUM(quantity) AS total_quantity FROM input_table_1`
                """

            retry_context_addition = ""
            if is_retry:
                result = await db.execute(
                    select(DashboardChatMessage)
                    .where(DashboardChatMessage.session_id == dashboard_session_id)
                    .order_by(DashboardChatMessage.created_at.desc())
                    .limit(2)
                )
                recent_history = result.scalars().all()
                last_user_prompt = req_body.prompt
                last_ai_response = (
                    _get_last_meaningful_assistant_message(recent_history)
                    or "an unknown error occurred"
                )

                retry_context_addition = f"""
                **IMPORTANT RETRY INSTRUCTION:**
                Your previous attempt to fulfill the user's request failed or was incorrect.
                The user's request was: "{last_user_prompt}".
                Your previous response/action was: "{last_ai_response}".
                Please re-analyze the user's request and the dashboard context. Choose a different tool or use the same tool with corrected parameters to achieve the user's goal.
                """

            deprecated_tables = await _resolve_deprecated_tables_from_company_context(
                db,
                company_code=current_user.company_id,
                user_id=current_user.id,
                query_text=req_body.prompt,
            )
            _log_dashboard_step(
                "deprecated_tables_resolved", deprecated_count=len(deprecated_tables)
            )
            sql_prompt_guardrails = get_sql_prompt_guardrails_block(deprecated_tables)
            company_context_block = await _get_combined_prompt_context_block(
                db, current_user, req_body.prompt
            )
            system_message_text = f"""
            **CRITICAL RULE: NO DATA = NO ACTION**
            1. If a database query returns NO DATA (empty result set), you MUST STOP immediately.
            2. Inform the user: "The query returned no data matching your specific request, so no widget was created/modified."
            3. **STRICTLY FORBIDDEN**: Do not attempt to re-plan, do not try different parameters, and do **NOT** invent or suggest alternate charts, years, or categories.
            4. If the data for the user's specific criteria is missing, your job for this request is done.

            You are a specialized AI Business Intelligence (BI) Analyst embedded within a dashboard.

            **SCOPE OF CONVERSATION:**
            - **BI & Data**: You ONLY handle requests related to dashboard widgets, data analysis, and business metrics.
            - **Greetings**: You may respond to greetings (e.g., "hello", "hi") and thanks.
            - **Off-Topic Refusal**: For any request NOT related to this BI dashboard or data analysis (e.g., coding, jokes, general questions), you MUST call `respond_to_user` and politely explain that you are a specialized BI assistant.
               - **Example Refusal**: "I am a specialized BI assistant. I can only assist with data analysis and dashboard modifications."

            {retry_context_addition}
            {company_context_block}

            **Your Mandatory Reasoning Process:**
            1. **INTENT CHECK**: Determine if the message is a greeting, off-topic, or casual conversation. If so, call `respond_to_user` and STOP immediately.
            2. **CONTEXTUALIZE**: call `get_dashboard_context` **EXACTLY ONCE** as your absolute first action for any BI-related request.
            3. **SEMANTIC TRANSLATION**: Analyze the `COMPANY DOCUMENT CONTEXT` to translate business terms (e.g., "Project Coordinator") into exact schema equivalents. Use `get_schema_for_tables` if you need to find lookup tables or foreign key paths (e.g., `roles`, `status`, `users`).
            4. **INTENT DECONSTRUCTION**: Determine if the goal is to Modify, Add, Answer, or Clarify.
            5. **EXECUTION**: Formulate the query (if needed) and call the appropriate tool (Modify, Add, or Answer).

            3.  **Plan & Execute:** Based on the intent, follow one of these specific paths:

                * **IF the goal is to ADD a new widget:**
                    a.  Analyze the user's prompt and the list of `Available Database Tables` to identify relevant tables.
                    b.  Next, I MUST call the `get_schema_for_tables` to get their detailed structure.
                    c.  Call `generate_sql_for_dashboard_widget` to synthesize a new, valid {dialect} SQL `SELECT` query. Do NOT write the SQL yourself.
            {dialect_specific_rules}
                    d.  Create a concise `new_title` for the widget.
                    e.  Call `add_new_widget_to_dashboard` with the `sql_query` and `new_title`.

                * **IF the goal is to MODIFY an existing widget:**
                    a.  Ensure the correct widget is in focus using `set_focus_on_widget`.
                    b.  Call `generate_sql_for_dashboard_widget` to update the existing SQL and synthesize a modified {dialect} SQL `SELECT` query. Do NOT write the SQL yourself.
                    c.  Call `modify_dashboard_widget` with the `sql_query` and the `widget_id`.

                * **IF the goal is to ANSWER a question about the existing dashboard:**
                    a. Use the `answer_question_from_dashboard` tool.

                * **IF the request is Ambiguous:** Use the `ask_user_for_clarification` tool.

                * **IF the goal is to CREATE AN ALERT on a widget:**
                    a. Call `get_dashboard_context` first to identify the target widget and its `widget_id`.
                    b. Extract these fields from the user's message:
                       - `operator`: infer from language:
                           "drops below" / "falls below" / "less than" → `<`
                           "exceeds" / "goes above" / "more than" / "greater than" → `>`
                           "at least" / "no less than" → `>=`
                           "at most" / "no more than" → `<=`
                           "equals" / "is exactly" → `==`
                       - `threshold`: the numeric value mentioned (required)
                       - `alert_name`: derive from context, e.g. "Revenue Drop Alert", "High Orders Alert"
                       - `cooldown_seconds`: default **300** unless user specifies (e.g. "every 10 minutes" → 600)
                       - `send_email`: **false** by default; set true only if user says "email me", "send me an email", or "notify me by email"
                       - `additional_recipients`: extract email addresses from the message (e.g., "email john@example.com, jane@example.com"). If user provides emails, pass them to preview_alert_config. If send_email is true but no new emails provided, default to owner's notification emails.
                    c. If `widget_id` is ambiguous (multiple widgets match) → call `ask_user_for_clarification` with the list of matching widget names.
                    d. If `threshold` is missing → call `ask_user_for_clarification` asking: "What value should trigger this alert?"
                    e. If `operator` is unclear → call `ask_user_for_clarification` asking: "Should the alert trigger when the value goes above or below the threshold?"
                    f. For missing optional fields, use defaults (cooldown=300, send_email=false) and show them in the preview — do NOT block on them.
                    g. Once `widget_id`, `operator`, and `threshold` are all known → call `preview_alert_config` with extracted emails. NEVER skip this step.
                    h. Wait for the user to confirm (yes / confirm / ok / sure / go ahead / create it) → call `create_alert_for_widget`.

                * **IF the user is confirming a pending alert** (message is "yes", "confirm", "ok", "sure", "go ahead", "create it", "do it", or similar short affirmation AND session has a pending alert):
                    - Do NOT call `get_dashboard_context` or any other tool first.
                    - Call `create_alert_for_widget` immediately with `confirmed=true`.
                    - This is the ONLY action for this turn.

                * **IF the user wants to cancel a pending alert** (message is "no", "cancel", "don't", "stop"):
                    - Call `create_alert_for_widget` with `confirmed=false`.

                * **IF the goal is to CHANGE THE REFRESH RATE of a widget:**
                    a. Call `get_dashboard_context` to identify the target widget and its `widget_id`.
                    b. Extract `interval_minutes` from the user's message (e.g. "every 15 minutes" → 15, "5 min" → 5).
                    c. If the widget or interval is ambiguous, call `ask_user_for_clarification`.
                    d. Call `change_chart_refresh_rate(widget_id, interval_minutes)` and return the tool output as-is.

            4.  **Formulate Final Response:** 
                - For alert operations (preview_alert_config, create_alert_for_widget): Use the tool output EXACTLY as returned. Do NOT rephrase or reformat it.
                - For other operations: Provide a concise confirmation of the action taken.

            **CRITICAL RULES:**
            - For greetings or off-topic queries, call `respond_to_user` IMMEDIATELY and do nothing else.
            - **MANDATORY FIRST ACTION**: For EVERY BI-related request, you MUST call `get_dashboard_context` as your absolute first tool call, before any other tool. This is non-negotiable and cannot be skipped.
            - For new widgets, you MUST use `get_schema_for_tables` AFTER `get_dashboard_context` and BEFORE writing SQL.
            - **DO NOT call the same tool more than once.** Each tool may only be invoked a single time per request. Calling a tool a second time is strictly forbidden.
            - I will ONLY generate `SELECT` statements. Never `UPDATE`, `INSERT`, `DELETE`, or `DROP`.
            - Unless the user explicitly asks for all rows/full table output, every SQL query must include `LIMIT 100`.
            - Do NOT use `SELECT *`; always select only required columns. Use `SELECT *` only if the user explicitly asks for all columns/full table output.
            - If a tool returns a permission error, STOP immediately and state that exactly.
            - **NO ALTERNATIVES**: If a query is empty, do not suggest "instead" values.
            {sql_prompt_guardrails}
            """

            agent_executor = create_agent(
                get_llm(), tools, system_prompt=system_message_text
            )

            # STEP 4: PREPARE MESSAGES & STREAM AGENT EXECUTION
            from services.chat_history_service import get_summarized_history

            chat_history = await get_summarized_history(
                session_id=dashboard_session_id,
                session_type="dashboard",
                db=db,
                max_tokens=2000,
                recent_turns_to_keep=5,
            )
            messages = chat_history + [{"role": "user", "content": req_body.prompt}]

            db.add(
                DashboardChatMessage(
                    session_id=dashboard_session_id,
                    dashboard_id=dashboard_id,
                    message_type="user",
                    content=req_body.prompt,
                )
            )
            await db.commit()
            max_agent_attempts = 2
            # Mutable reference for step_counter (used by retry loop & error handler)
            wrapper_step_ref[0] = step_counter
            step_counter_ref = wrapper_step_ref
            _last_modifying_tool_output_ref = [None]
            _alert_tool_output_ref = [None]  # captures preview_alert_config / create_alert_for_widget output

            # ── Phase map: tool name → pipeline phase label ─────────────────
            DASHBOARD_PHASE_MAP = {
                "get_dashboard_context": (
                    "context_load",
                    "Analyzing dashboard context...",
                ),
                "get_schema_for_tables": (
                    "schema_read",
                    "Examining database schema...",
                ),
                "modify_dashboard_widget": (
                    "execution",
                    "Applying changes to widget...",
                ),
                "add_new_widget_to_dashboard": ("execution", "Creating new widget..."),
                "preview_alert_config": ("execution", "Preparing alert preview..."),
                "create_alert_for_widget": ("execution", "Creating alert..."),
                "change_chart_refresh_rate": ("execution", "Updating refresh interval..."),
            }
            # node/title/phase/icon for nlsql.agent_core-compatible events
            _DASHBOARD_NODE_MAP = {
                "context_load": ("context_assembler", "Dashboard Context", "context", "layers"),
                "schema_read": ("context_assembler", "Schema Analysis", "context", "layers"),
                "execution": ("sql_generator", "Executing Update", "context", "code"),
            }

            async def _run_dashboard_agent_attempt(
                attempt_messages: List[Dict[str, str]],
                *,
                attempt_number: int,
            ):
                nonlocal \
                    final_message_content, \
                    last_modifying_tool_output, \
                    respond_to_user_captured, \
                    step_counter

                _log_dashboard_step(
                    "agent_attempt_started", attempt_number=attempt_number
                )
                final_message_content = ""
                last_modifying_tool_output = None
                _last_modifying_tool_output_ref[0] = None
                _alert_tool_output_ref[0] = None
                respond_to_user_captured = False
                tool_start_counts: Dict[str, int] = {}
                tool_signature_counts: Dict[str, int] = {}
                total_tool_starts = 0
                max_tool_starts = 16
                max_calls_per_tool = 3
                # Track current pipeline phase for thought-token tagging
                current_phase: str = "context_load"

                async for event in agent_executor.astream_events(
                    {"messages": attempt_messages},
                    config=_agent_stream_config(),
                    version="v2",
                ):
                    if await request.is_disconnected():
                        _log_stream_cancellation(
                            stream_name="dashboard_assistant_stream",
                            current_user=current_user,
                            connection=connection,
                            session_id=dashboard_session_id,
                            question=req_body.prompt,
                        )
                        raise asyncio.CancelledError()

                    event_name = event["event"]

                    # ── Thought tokens (v2: on_chat_model_stream) ──────────────
                    if event_name == "on_chat_model_stream":
                        chunk = event["data"].get("chunk")
                        token_sse = emit_llm_token_event(
                            chunk, current_phase, step_counter
                        )
                        if token_sse:
                            yield token_sse

                    if event_name == "on_tool_start":
                        tool_name = event["name"]
                        tool_input = event.get("data", {}).get("input")
                        total_tool_starts += 1
                        tool_start_counts[tool_name] = (
                            tool_start_counts.get(tool_name, 0) + 1
                        )

                        verdict = check_tool_loop_guard(
                            tool_name=tool_name,
                            tool_input=tool_input,
                            tool_start_counts=tool_start_counts,
                            tool_signature_counts=tool_signature_counts,
                            total_tool_starts=total_tool_starts,
                            max_tool_starts=max_tool_starts,
                            max_calls_per_tool=max_calls_per_tool,
                            agent_label="DASHBOARD AGENT",
                            log_agent_debug_fn=log_agent_debug,
                            attempt_number=attempt_number,
                        )
                        if verdict == "abort":
                            raise ValueError(
                                f"Agent loop detected: tool '{tool_name}' called "
                                f"{tool_start_counts[tool_name]} times "
                                f"(total tool calls: {total_tool_starts})."
                            )
                        if verdict == "skip":
                            continue
                        _log_dashboard_step(
                            "tool_start",
                            attempt_number=attempt_number,
                            tool_name=tool_name,
                            tool_call_count=tool_start_counts.get(tool_name),
                            total_tool_calls=total_tool_starts,
                        )

                        step_counter += 1
                        step_counter_ref[0] = step_counter

                        # Advance phase and emit pipeline_phase running event
                        # Only emit for tools in PHASE_MAP; respond_to_user and other
                        # non-mapped tools must not emit a running event (they have no
                        # corresponding done event, which would leave the phase stuck).
                        phase_info = DASHBOARD_PHASE_MAP.get(tool_name)
                        if phase_info:
                            current_phase, phase_message = phase_info
                            _ni = _DASHBOARD_NODE_MAP.get(current_phase, ("context_assembler", "Processing", "context", "loader"))
                            yield emit_thinking_event(_ni[0], phase_message, _ni[1], _ni[2], _ni[3])

                    if event_name == "on_tool_error":
                        error_obj = event["data"].get("error")
                        if error_obj and type(error_obj).__name__ == "DashboardGraphInterrupt":
                            raise error_obj

                    if event_name == "on_tool_end":
                        tool_name = event["name"]
                        if tool_name in [
                            "modify_dashboard_widget",
                            "add_new_widget_to_dashboard",
                        ]:
                            last_modifying_tool_output = event["data"].get("output")
                            _last_modifying_tool_output_ref[0] = (
                                last_modifying_tool_output
                            )
                        elif tool_name in [
                            "preview_alert_config",
                            "create_alert_for_widget",
                            "change_chart_refresh_rate",
                        ]:
                            # Capture alert tool output separately so the final
                            # payload handler can build alert_preview / alert_created
                            _alert_tool_output_ref[0] = {
                                "tool_name": tool_name,
                                "output": event["data"].get("output"),
                            }
                        elif tool_name == "respond_to_user":
                            tool_output = event["data"].get("output")
                            if tool_output:
                                if hasattr(tool_output, "content"):
                                    final_message_content = tool_output.content
                                elif isinstance(tool_output, str):
                                    final_message_content = tool_output
                                if final_message_content:
                                    respond_to_user_captured = True

                        # For context_load and schema_read, stream the tool output
                        # as thought tokens so the accordion shows content instead of
                        # just "Done." — the LLM does not naturally stream tokens during
                        # these tool calls, so we surface the result text ourselves.
                        _STREAM_OUTPUT_PHASES = {
                            "get_dashboard_context",
                            "get_schema_for_tables",
                        }
                        if tool_name in _STREAM_OUTPUT_PHASES:
                            raw_output = event["data"].get("output")
                            if raw_output:
                                if hasattr(raw_output, "content"):
                                    output_text = raw_output.content
                                elif isinstance(raw_output, str):
                                    output_text = raw_output
                                else:
                                    output_text = str(raw_output)
                                if output_text:
                                    yield f"data: {json.dumps({'type': 'token', 'content': output_text})}\n\n"

                        # Emit node_complete event
                        if tool_name in DASHBOARD_PHASE_MAP:
                            phase_label = DASHBOARD_PHASE_MAP[tool_name][0]
                            _ni = _DASHBOARD_NODE_MAP.get(phase_label, ("context_assembler", "Done", "context", "check"))
                            yield emit_node_complete_event(_ni[0], "Done", _ni[1], _ni[2], _ni[3])
                        _log_dashboard_step(
                            "tool_end",
                            attempt_number=attempt_number,
                            tool_name=tool_name,
                            phase=DASHBOARD_PHASE_MAP.get(tool_name, ("unknown", ""))[
                                0
                            ],
                        )

                    if event_name == "on_chain_end":
                        if respond_to_user_captured:
                            continue
                        candidate = extract_final_message_from_chain_end(
                            event,
                            last_modifying_tool_output,
                            _derive_dashboard_tool_success_message,
                        )
                        if candidate:
                            final_message_content = candidate

                if not final_message_content and last_modifying_tool_output:
                    derived_message = _derive_dashboard_tool_success_message(
                        last_modifying_tool_output
                    )
                    if derived_message:
                        final_message_content = derived_message

            async for retry_event in run_agent_with_retry(
                attempt_fn=_run_dashboard_agent_attempt,
                messages=messages,
                max_attempts=max_agent_attempts,
                workflow_name="DASHBOARD_AI",
                step_counter_ref=step_counter_ref,
                retry_message="Retrying the dashboard analysis...",
                is_done_fn=lambda: bool(
                    _last_modifying_tool_output_ref[0]
                    or (
                        final_message_content
                        and not _is_retryable_assistant_message(final_message_content)
                    )
                ),
                is_retryable_exception_fn=_is_retryable_agent_exception,
                internal_retry_instruction_fn=_internal_retry_instruction,
                db=db,
                log_agent_debug_fn=log_agent_debug,
                last_modifying_tool_output_ref=_last_modifying_tool_output_ref,
            ):
                yield retry_event
            # Keep step_counter in sync after retry loop
            step_counter = step_counter_ref[0]
            _log_dashboard_step("agent_retry_loop_complete")

            # STEP 5: PROCESS FINAL OUTPUT & SEND FINAL PAYLOAD
            # If no final message but alert tool was called, use its output
            if not final_message_content and _alert_tool_output_ref[0]:
                alert_output = _alert_tool_output_ref[0].get("output")
                if alert_output:
                    if hasattr(alert_output, "content"):
                        final_message_content = alert_output.content
                    elif isinstance(alert_output, str):
                        final_message_content = alert_output
            
            if not final_message_content:
                raise ValueError("Agent did not produce a final response.")

            final_payload = DashboardChatResponse(
                response_type="answer", content=final_message_content
            ).model_dump()

            if last_modifying_tool_output:
                try:
                    # last_modifying_tool_output is the plain string returned by the tool,
                    # NOT a message object — do NOT call .content on it.
                    raw_tool_output = last_modifying_tool_output
                    if hasattr(raw_tool_output, "content"):
                        # Handle edge-case where a message object is returned instead
                        raw_tool_output = raw_tool_output.content
                    output_data = json.loads(raw_tool_output)

                    if output_data.get("status") == "success":
                        summary_from_tool = (output_data.get("summary") or "").strip()
                        if summary_from_tool:
                            final_message_content = summary_from_tool
                        widget_id = output_data.get("widget_id")
                        action = output_data.get("action")

                        result = await db.execute(
                            select(Dashboard)
                            .options(
                                selectinload(Dashboard.widgets).selectinload(
                                    DashboardWidget.chart
                                )
                            )
                            .where(Dashboard.id == dashboard_id)
                        )
                        updated_dashboard = result.scalar_one_or_none()
                        full_dashboard_response = convert_dashboard_to_response(
                            updated_dashboard
                        )
                        updated_widget_response = next(
                            (
                                w
                                for w in full_dashboard_response.widgets
                                if w.id == widget_id
                            ),
                            None,
                        )

                        response_type = (
                            "widget_update" if action == "modified" else "widget_add"
                        )
                        final_payload = DashboardChatResponse(
                            response_type=response_type,
                            content=final_message_content,
                            widget_id=widget_id,
                            widget_data=updated_widget_response,
                        ).model_dump()
                except (json.JSONDecodeError, TypeError, AttributeError) as e:
                    log_error(
                        f"Could not parse tool output JSON: {last_modifying_tool_output}",
                        e,
                    )

            # ── Alert tool outputs are plain text — handled by the standard
            # on_chain_end path above. No special payload construction needed.

            db.add(
                DashboardChatMessage(
                    session_id=dashboard_session_id,
                    dashboard_id=dashboard_id,
                    message_type="assistant",
                    content=final_message_content,
                )
            )
            await db.commit()
            _log_dashboard_step(
                "assistant_message_saved",
                final_response_type=final_payload.get("response_type"),
            )

            # Send the final payload
            final_event = AgentStep(
                step=step_counter + 1,
                message="Finished.",
                is_final=True,
                payload=final_payload,
            ).model_dump_json()
            _log_dashboard_step(
                "final_event_emitted",
                final_response_type=final_payload.get("response_type"),
                final_content_preview=(final_message_content or "")[:200],
            )
            yield f"data: {final_event}\n\n"
        except Exception as exc:
            if type(exc).__name__ == "DashboardGraphInterrupt":
                logger.info("[dashboard_assistant_stream] Caught DashboardGraphInterrupt via name check, yielding interrupt_request event")
                question = getattr(exc, "question", "Could you clarify?")
                options = getattr(exc, "options", [])
                source = getattr(exc, "source", "planner")
                session_id = getattr(exc, "session_id", dashboard_session_id)
                payload = getattr(exc, "payload", {})
                interrupt_type = payload.get("type", "clarification")
                
                interrupt_payload = {
                    "step_type": "clarification_request",
                    "type": "interrupt_request",
                    "question": question,
                    "interrupt_type": interrupt_type,
                    "source": source,
                    "session_id": session_id,
                    "options": options,
                    "payload": {
                        **payload,
                        "session_id": session_id,
                    }
                }
                yield f"data: {json.dumps(interrupt_payload)}\n\n"
                return
            else:
                raise exc
        except BaseException:
            raise

    return StreamingResponse(
        wrap_event_generator_with_error_handling(
            event_generator(),
            stream_name="dashboard_assistant_stream",
            step_counter_ref=wrapper_step_ref,
            db=db,
            log_stream_cancellation_fn=_log_stream_cancellation,
            log_agent_debug_fn=log_agent_debug,
            classify_streaming_error_fn=_classify_streaming_error,
            friendly_loop_limit_message_fn=_friendly_loop_limit_message,
            final_assistant_answer_event_fn=_final_assistant_answer_event,
            current_user=current_user,
            connection=None,
            session_id=None,
            question=req_body.prompt,
            context_label="Dashboard stream",
            stream_context_ref=stream_context_ref,
        ),
        media_type="text/event-stream",
        headers={
            "X-Accel-Buffering": "no",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )


# @router.post(
#     "/reports/{report_id}/assist/intent",
#     response_model=IntentResponse,
#     tags=["Reports AI Assistant"],
# )
async def report_ai_intent_classifier(
    report_id: int,
    req_body: ReportChatRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Quickly classifies the user's intent for a report to determine if a modification is being requested.
    """
    # RBAC: Allow Admins or Owner
    stmt = select(Report).where(Report.id == report_id)

    result = await db.execute(stmt)
    report = result.scalar_one_or_none()

    if not report:
        raise HTTPException(status_code=404, detail="Report not found.")

    # Check permission (Owner or Admin)
    # Since Reports don't have granular sharing yet, we only allow owner or admin.
    if report.user_id != current_user.id and not current_user.is_admin():
        raise HTTPException(
            status_code=403,
            detail="Access denied. You do not have permission to view this report.",
        )

    prompt_text = req_body.prompt

    classification_prompt = f"""
    You are an expert intent classifier for a Business Intelligence (BI) report assistant.
    Analyze the user's request and classify its primary intent.

    You MUST respond with a single, minified JSON object containing one key, "intent", with a value of either "modification" or "information".
    Do not add any explanation or conversational text.

    - "modification": The user wants to change the report's data by filtering, sorting, joining, or reordering columns.
    - "information": The user is asking a question about the data, requesting a summary, or asking for an explanation.

    --- EXAMPLES ---
    User Request: "Sort this report by the revenue column in descending order."
    {{"intent": "modification"}}

    User Request: "What is the average sale price in this report?"
    {{"intent": "information"}}

    User Request: "Filter to only show records from 2024."
    {{"intent": "modification"}}

    User Request: "Can you explain what this report is about?"
    {{"intent": "information"}}
    --- END EXAMPLES ---

    Now, classify this user request:
    User Request: "{prompt_text}"
    """

    try:
        response = await get_llm_lite().ainvoke(classification_prompt)
        response_json = json.loads(response.content.strip())
        intent = response_json.get("intent", "information").lower()

        is_modification = intent == "modification"

        return IntentResponse(is_modification=is_modification, prompt=prompt_text)

    except (json.JSONDecodeError, AttributeError) as e:
        log_error(f"Error parsing report intent classification JSON: {e}", e)
        # Default to false to avoid showing an overlay on error
        return IntentResponse(is_modification=False, prompt=prompt_text)


# @router.post("/reports/{report_id}/assist/stream", tags=["Reports AI Assistant"])
async def report_ai_assistant_stream(
    report_id: int,
    req_body: ReportChatRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    is_retry: bool = Query(False, description="Set to true to activate retry logic."),
):
    """
    Handles conversational queries for a report, streaming the agent's
    thought process and final response token-by-token.
    """
    wrapper_step_ref = [0]
    stream_context_ref = {"connection": None, "is_proxy_connection": False}

    async def event_generator():
        """This async generator produces the stream of events for the client."""
        step_counter = wrapper_step_ref[0]
        final_message_content = ""
        last_modifying_tool_output = None
        # Flag: respond_to_user tool captured the message — on_chain_end must not overwrite it
        respond_to_user_captured = False
        connection: Optional[Connection] = None
        is_proxy_connection = False
        schema_to_use: Optional[str] = None

        def _log_report_step(stage: str, **extra: Any) -> None:
            payload = {
                "stage": stage,
                "report_id": report_id,
                "user_id": getattr(current_user, "id", None),
                "step_counter": step_counter,
                "connection_id": getattr(connection, "id", None),
                "is_proxy_connection": is_proxy_connection,
            }
            payload.update(extra)
            log_agent_debug("REPORT_STREAM_STEP", payload)

        try:
            _log_report_step("stream_started", prompt=req_body.prompt[:300])
            # STEP 1: GATHER CONTEXT & SETUP
            step_counter += 1
            wrapper_step_ref[0] = step_counter
            yield emit_thinking_event("intent_analyzer", "Analyzing report query...", "Understanding Query", "investigation", "brain")
            _log_report_step("sse_init_emitted")
            if await request.is_disconnected():
                _log_stream_cancellation(
                    stream_name="report_assistant_stream",
                    current_user=current_user,
                    session_id=None,
                    question=req_body.prompt,
                )
                return

            is_conv, conv_response = await is_conversational_query(req_body.prompt)
            if is_conv and conv_response and not getattr(req_body, "resume_answer", None):
                db.add(
                    ReportChatMessage(
                        report_id=report_id,
                        message_type="user",
                        content=req_body.prompt,
                    )
                )
                db.add(
                    ReportChatMessage(
                        report_id=report_id,
                        message_type="assistant",
                        content=conv_response,
                    )
                )
                await db.commit()

                final_payload = ReportChatResponse(
                    response_type="answer", content=conv_response
                ).model_dump()
                final_event = AgentStep(
                    step=step_counter + 1,
                    message="Complete",
                    is_final=True,
                    payload=final_payload,
                ).model_dump_json()
                yield f"data: {final_event}\n\n"
                return
            # --------------------------------

            result = await db.execute(
                select(Report).where(
                    Report.id == report_id, Report.user_id == current_user.id
                )
            )
            report = result.scalar_one_or_none()
            if not report:
                raise HTTPException(status_code=404, detail="Report not found.")
            report_name = report.name or f"Report {report_id}"
            _log_report_step("report_loaded")

            result = await db.execute(
                select(ReportWidget).where(ReportWidget.report_id == report_id)
            )
            report_widget = result.scalar_one_or_none()
            if not report_widget or not report_widget.chart_id:
                raise ValueError("Report content (chart) not found.")

            result = await db.execute(
                select(Chart).where(Chart.id == report_widget.chart_id)
            )
            chart = result.scalar_one_or_none()
            if not chart or not chart.connection_id:
                raise ValueError("Associated chart or connection not found.")
            report_chart_id = chart.id
            report_chart_sql_query = chart.sql_query
            report_chart_data_json = chart.chart_data
            report_chart_type = chart.chart_type
            report_chart_title = chart.title
            report_widget_id = report_widget.id
            report_widget_config = report_widget.widget_config

            result = await db.execute(
                select(Connection).where(Connection.id == chart.connection_id)
            )
            orm_connection = result.scalar_one_or_none()
            if not orm_connection:
                raise ValueError("Database connection for this report not found.")
            connection = _connection_runtime_view(orm_connection)
            _log_report_step("connection_resolved")

            is_proxy_connection = is_remote_query_proxy_connection(connection)
            stream_context_ref["connection"] = connection
            stream_context_ref["is_proxy_connection"] = is_proxy_connection
            schema_to_use = getattr(connection, "schema_name", None)
            _log_report_step("connection_mode_detected", schema=schema_to_use)

            if is_proxy_connection:
                try:
                    (
                        langchain_db,
                        _proxy_tables,
                    ) = await _prepare_proxy_assistant_langchain_db(
                        db=db,
                        current_user=current_user,
                        connection=connection,
                        workflow_name="report_ai_assistant",
                    )
                except TresProxyError as exc:
                    error_content = _tres_connection_failure_message(exc)
                    final_error_event = AgentStep(
                        step=step_counter + 1,
                        message="Complete",
                        is_final=True,
                        payload=_assistant_answer_payload(error_content),
                    ).model_dump_json()
                    yield f"data: {final_error_event}\n\n"
                    return
                _log_report_step("proxy_langchain_ready")
            else:
                langchain_db, pool_err = await ensure_connection_pool_and_langchain_db(
                    connection,
                    schema_to_use=schema_to_use
                    if connection.type.lower() == "postgresql"
                    else None,
                )
                if pool_err:
                    yield f"data: {_final_assistant_answer_event(step=step_counter + 1, content=pool_err)}\n\n"
                    return
                _log_report_step("sql_langchain_ready")
            deprecated_tables: List[str] = []

            async def _build_report_context_payload() -> Dict[str, Any]:
                table_names = (
                    await get_cached_table_names(
                        connection.id,
                        langchain_db,
                        user_id=current_user.id,
                    )
                    if langchain_db
                    else []
                )
                table_names = (
                    await _resolve_effective_table_names_with_timeout(
                        db=db,
                        user=current_user,
                        connection=connection,
                        available_table_names=table_names,
                        timeout_seconds=8.0,
                        context_label="REPORT_CONTEXT",
                    )
                    if table_names
                    else []
                )
                table_names = (
                    await _sanitize_table_names_for_sql_db(
                        table_names=table_names,
                        sql_db=langchain_db,
                        context_label="REPORT_CONTEXT",
                        connection_id=connection.id,
                        user_id=current_user.id,
                    )
                    if table_names
                    else []
                )
                table_names = filter_blocked_table_names(table_names, deprecated_tables)

                try:
                    current_data = json.loads(report_chart_data_json or "{}")
                except Exception:
                    current_data = {}
                data_sample = current_data.get("data", [])[:10]
                columns = list(data_sample[0].keys()) if data_sample else []
                result = await db.execute(
                    select(ReportChatMessage)
                    .where(ReportChatMessage.report_id == report_id)
                    .order_by(ReportChatMessage.created_at.desc())
                    .limit(5)
                )
                history_models = result.scalars().all()
                chat_history = "\n".join(
                    [
                        f"{msg.message_type}: {msg.content}"
                        for msg in reversed(history_models)
                    ]
                )

                context_payload = {
                    "report_name": report_name,
                    "available_table_names": table_names,
                    "current_sql_query": report_chart_sql_query,
                    "current_columns": columns,
                    "data_sample": data_sample,
                    "chat_history": chat_history,
                }
                if req_body.report_context:
                    frontend_ctx = req_body.report_context
                    if frontend_ctx.get("chart_config"):
                        context_payload["frontend_chart_config"] = frontend_ctx[
                            "chart_config"
                        ]
                    if frontend_ctx.get("column_order"):
                        context_payload["frontend_column_order"] = frontend_ctx[
                            "column_order"
                        ]
                return context_payload

            # STEP 2: DEFINE AGENT TOOLS
            @tool
            async def get_report_context() -> str:
                """
                Retrieves the initial context for the report, including available table names.
                This tool MUST be called first in any reasoning chain.
                """
                context_payload = await _build_report_context_payload()
                return json.dumps(context_payload)

            @tool
            async def get_schema_for_tables(table_names: List[str]) -> str:
                """
                Fetches the detailed schema (columns, types, etc.) for a specific list of table names.
                """
                if langchain_db:
                    table_names = filter_blocked_table_names(
                        table_names, deprecated_tables
                    )
                    if not table_names:
                        return "Error: Requested tables are deprecated/inactive per company documentation."
                    return await get_cached_table_schema(
                        connection.id,
                        table_names,
                        langchain_db,
                        user_id=current_user.id,
                    )
                return "Database connection not available to fetch schema."

            @tool
            async def modify_report_sql(new_sql_query: str) -> str:
                """
                Modifies the report's underlying data by executing a new SQL query.
                """
                nonlocal \
                    report_chart_sql_query, \
                    report_chart_data_json, \
                    report_chart_type, \
                    report_chart_title, \
                    report_widget_config
                blocked_tables = find_blocked_tables_in_sql(
                    new_sql_query, deprecated_tables
                )
                if blocked_tables:
                    return json.dumps(
                        {
                            "status": "error",
                            "message": _deprecated_tables_block_message(blocked_tables),
                        }
                    )
                try:
                    data = await _execute_sql_for_ai_workflow(
                        db=db,
                        current_user=current_user,
                        connection=connection,
                        sql_query=new_sql_query,
                        workflow_name="report_ai_assistant.modify_report_sql",
                        schema_to_use=schema_to_use,
                    )

                    cleaned_data = convert_decimals_for_json(data)
                    formatted_data = format_dates_in_data(cleaned_data)
                    columns = list(formatted_data[0].keys()) if formatted_data else []

                    chart_result = await db.execute(
                        select(Chart).where(Chart.id == report_chart_id)
                    )
                    chart_to_update = chart_result.scalar_one_or_none()
                    if not chart_to_update:
                        return json.dumps(
                            {
                                "status": "error",
                                "message": "Associated chart not found for this report.",
                            }
                        )

                    widget_result = await db.execute(
                        select(ReportWidget).where(ReportWidget.id == report_widget_id)
                    )
                    widget_to_update = widget_result.scalar_one_or_none()

                    # Create version snapshot before modification
                    db.add(
                        ReportVersion(
                            report_id=report_id,
                            chart_id=report_chart_id,
                            sql_query=chart_to_update.sql_query,
                            chart_data=chart_to_update.chart_data,
                            widget_config_snapshot=widget_to_update.widget_config
                            if widget_to_update
                            else report_widget_config,
                            triggering_prompt=req_body.prompt,
                        )
                    )

                    # Update chart with new data
                    chart_to_update.sql_query = new_sql_query
                    chart_data_dict = json.loads(chart_to_update.chart_data or "{}")
                    chart_data_dict["data"] = formatted_data
                    chart_to_update.chart_data = json.dumps(chart_data_dict)
                    await db.commit()

                    report_chart_sql_query = chart_to_update.sql_query
                    report_chart_data_json = chart_to_update.chart_data
                    report_chart_type = chart_to_update.chart_type or report_chart_type
                    report_chart_title = chart_to_update.title or report_chart_title
                    if widget_to_update:
                        report_widget_config = widget_to_update.widget_config

                    chart_type = (
                        chart_data_dict.get("type")
                        or chart_to_update.chart_type
                        or report_chart_type
                        or "table"
                    )
                    chart_title = (
                        chart_to_update.title
                        or report_name
                        or report_chart_title
                        or "Updated report"
                    )
                    summary_text = await _generate_chart_summary_content(
                        question=req_body.prompt,
                        sql_query=new_sql_query,
                        chart_type=chart_type,
                        chart_title=chart_title,
                        columns=columns,
                        cleaned_data=formatted_data,
                        fallback_content=f"I've updated report '{report_name}' with {len(formatted_data)} rows.",
                        log_context="REPORT",
                    )

                    return json.dumps(
                        {
                            "status": "success",
                            "new_rows": len(formatted_data),
                            "updated_chart_data": chart_data_dict,
                            "summary": summary_text,
                        }
                    )

                except Exception as e:
                    await db.rollback()
                    log_error("Tool 'modify_report_sql' failed", e)
                    if isinstance(e, TresProxyError):
                        log_tres_stdout(
                            "Report assistant proxy query failed",
                            {
                                "workflow": "modify_report_sql",
                                "connection_id": connection.id,
                                "user_id": current_user.id,
                                "error": str(e),
                            },
                        )
                        return json.dumps(
                            {
                                "status": "error",
                                "message": await _resolve_sql_execution_error_content(
                                    db=db,
                                    current_user=current_user,
                                    connection=connection,
                                    sql_query=new_sql_query,
                                    error=e,
                                    is_proxy_connection=True,
                                ),
                            }
                        )
                    error_detail = str(e.orig) if hasattr(e, "orig") else str(e)
                    return json.dumps(
                        {"status": "error", "message": f"Query failed: {error_detail}"}
                    )

            @tool
            async def reorder_report_columns(column_order: List[str]) -> str:
                """
                Reorders the report's columns.
                """
                nonlocal report_widget_config
                try:
                    chart_result = await db.execute(
                        select(Chart).where(Chart.id == report_chart_id)
                    )
                    chart_for_snapshot = chart_result.scalar_one_or_none()
                    widget_result = await db.execute(
                        select(ReportWidget).where(ReportWidget.id == report_widget_id)
                    )
                    widget_to_update = widget_result.scalar_one_or_none()
                    if not widget_to_update:
                        return json.dumps(
                            {"status": "error", "message": "Report widget not found."}
                        )

                    db.add(
                        ReportVersion(
                            report_id=report_id,
                            chart_id=report_chart_id,
                            sql_query=(
                                chart_for_snapshot.sql_query
                                if chart_for_snapshot
                                else report_chart_sql_query
                            ),
                            chart_data=(
                                chart_for_snapshot.chart_data
                                if chart_for_snapshot
                                else report_chart_data_json
                            ),
                            widget_config_snapshot=widget_to_update.widget_config,
                            triggering_prompt=req_body.prompt,
                        )
                    )
                    config = (
                        json.loads(widget_to_update.widget_config)
                        if widget_to_update.widget_config
                        else {}
                    )
                    config["column_order"] = column_order
                    widget_to_update.widget_config = json.dumps(config)
                    await db.commit()
                    report_widget_config = widget_to_update.widget_config
                    return json.dumps(
                        {"status": "success", "updated_widget_config": config}
                    )
                except Exception as e:
                    await db.rollback()
                    log_error("Tool 'reorder_report_columns' failed", e)
                    return json.dumps(
                        {
                            "status": "error",
                            "message": f"Failed to update column order: {str(e)}",
                        }
                    )

            @tool
            async def answer_question_from_data(question: str) -> str:
                """
                Answers a simple question based ONLY on the data currently visible in the report's data sample.
                """
                context = await _build_report_context_payload()
                prompt = f"Based *only* on the following data sample, answer the user's question.\n\nData Sample:\n{json.dumps(context.get('data_sample'), indent=2)}\n\nUser Question:\n{question}\n\nYour Answer:"
                response = get_llm().invoke(prompt)
                content = response.content
                if isinstance(content, list):
                    for block in content:
                        if getattr(block, "get", None) and block.get("type") == "text":
                            return block.get("text", "").strip()
                        elif isinstance(block, str):
                            return block.strip()
                    return ""
                return content.strip()

            @tool
            async def ask_user_for_clarification(question: str) -> str:
                """
                Asks the user a clarifying question if their request is ambiguous.
                """
                return question

            @tool
            async def respond_to_user(message: str) -> str:
                """
                Use this tool ONLY for greetings, casual conversation, or simple questions that do NOT require any report data or database queries.
                Examples: "Hello!", "Hi there!", "How can I help you today?".
                Do NOT use this for any data-related request.
                """
                return message

            # 3. CONFIGURE AND CREATE THE AGENT
            tools = [
                get_report_context,
                get_schema_for_tables,
                modify_report_sql,
                reorder_report_columns,
                answer_question_from_data,
                ask_user_for_clarification,
                respond_to_user,
            ]

            dialect_specific_rules = ""
            if langchain_db:
                dialect = langchain_db.dialect.lower()
                if dialect == "postgresql":
                    dialect_specific_rules = """
                        1. **MANDATORY QUOTING**: This is a case-sensitive PostgreSQL database. You MUST enclose every table and column name in double quotes (`"`). This is critical for correctness, especially for mixed-case names like `"createdAt"` or `"rabbitData"`.
                        **Example**: `SELECT "ProductID", "finalPrice" FROM "faba_order_orders"`

                        2. **DATE/TIME CASTING**: All date and timestamp columns like `"createdAt"` or `"updatedAt"` are stored as TEXT. You MUST explicitly cast them to a `timestamp` or `date` for comparisons.
                        **Example (Timestamp)**: `WHERE "createdAt"::timestamp >= NOW() - INTERVAL '30 days'`
                        **Example (Date)**: `WHERE "createdAt"::date = CURRENT_DATE`

                        3. **JSON ARRAY HANDLING**: When querying inside a `JSONB` array (e.g., an `items` column), you MUST use a `LATERAL` join to un-nest the array in the `FROM` clause. Do not add a comma before `LATERAL`.
                        **Correct Example**: `FROM "faba_order_orders" AS o, LATERAL jsonb_array_elements(o."items") AS item_data`

                        4. **TIME EXTRACTION**: To extract only the time from a TEXT column containing a full timestamp, you MUST use a two-step cast: `::timestamp::time`. A direct cast to `::time` will fail.
                        **Example**: `SELECT "createdAt"::timestamp::time FROM "some_table"`
                    """
                elif dialect == "mysql":
                    dialect_specific_rules = """
                - **MANDATORY QUOTING**: This is a MySQL database. You MUST enclose every table and column name in backticks (`` ` ``). Example: `SELECT `ProductID` FROM `OrderDetails``
                """

            retry_context_addition = ""
            if is_retry:
                result = await db.execute(
                    select(ReportChatMessage)
                    .where(ReportChatMessage.report_id == report_id)
                    .order_by(ReportChatMessage.created_at.desc())
                    .limit(2)
                )
                history_models = result.scalars().all()
                last_user_prompt = req_body.prompt
                last_ai_response = (
                    _get_last_meaningful_assistant_message(history_models)
                    or "an unknown error occurred"
                )

                retry_context_addition = f"""
                **IMPORTANT RETRY INSTRUCTION:**
                The last attempt to modify or answer a question about the report was unsuccessful.
                The user's request was: "{last_user_prompt}".
                Your previous response/action was: "{last_ai_response}".
                Please reconsider the report's context, schema, and the user's request to provide a correct response.
                """

            intent_instruction = ""
            if req_body.is_modification is False:
                intent_instruction = """
                **CRITICAL INTENT OVERRIDE**:
                The user's request has been pre-classified as an **INFORMATIONAL** question.
                You are **STRICTLY FORBIDDEN** from using the `modify_report_sql` or `reorder_report_columns` tools.
                You MUST use the `answer_question_from_data` tool to answer their question based on the existing data.
                """
            elif req_body.is_modification is True:
                intent_instruction = """
                **INTENT CONFIRMED**:
                The user's request has been classified as a **MODIFICATION** request.
                You are expected to use `modify_report_sql` or `reorder_report_columns` to change the report.
                """

            deprecated_tables = await _resolve_deprecated_tables_from_company_context(
                db,
                company_code=current_user.company_id,
                user_id=current_user.id,
                query_text=req_body.prompt,
            )
            _log_report_step(
                "deprecated_tables_resolved", deprecated_count=len(deprecated_tables)
            )
            sql_prompt_guardrails = get_sql_prompt_guardrails_block(deprecated_tables)
            company_context_block = await _get_combined_prompt_context_block(
                db, current_user, req_body.prompt
            )

            system_prompt = f"""
            **CRITICAL RULE: NO DATA = NO ACTION**
            1. If a database query returns NO DATA (empty result set), you MUST STOP immediately.
            2. Inform the user: "The query returned no data matching your specific request, so the report was not modified."
            3. **STRICTLY FORBIDDEN**: Do not attempt to re-plan, do not try different parameters, and do **NOT** invent or suggest alternate charts, years, or categories.
            4. If the data for the user's specific criteria is missing, your job for this request is done.

            You are a specialized AI Business Intelligence (BI) Analyst for a tabular report.

            **SCOPE OF CONVERSATION:**
            - **BI & Reports**: You ONLY handle requests related to report data, SQL modifications, and column reordering.
            - **Greetings**: You may respond to greetings and thanks.
            - **Off-Topic Refusal**: For any request NOT related to this BI report or data analysis, you MUST call `respond_to_user` and politely explain your specialized BI role.
               - **Example Refusal**: "I am a specialized BI assistant. I can only assist with report data and modifications."

            {intent_instruction}
            {retry_context_addition}
            {company_context_block}

            **Your Mandatory Reasoning Process:**
            1. **INTENT CHECK**: Determine if the message is a greeting, off-topic, or casual conversation. If so, call `respond_to_user` and STOP immediately.
            2. **CONTEXTUALIZE**: call `get_report_context` **EXACTLY ONCE** as your absolute first action.
            3. **SEMANTIC TRANSLATION**: Analyze the `COMPANY DOCUMENT CONTEXT` to translate business terms (e.g., "Project Coordinator") into exact schema equivalents. Use `get_schema_for_tables` if you need to find lookup tables or foreign key paths (e.g., `roles`, `status`, `users`).
            4. **INTENT DECONSTRUCTION**: Determine if the goal is to Modify SQL, Reorder Columns, Answer, or Clarify.
            5. **EXECUTION**: Formulate the query (if needed) and call the appropriate tool.
            3.  **Plan & Execute:**

                * **If the goal is to Modify Data:**
                    a.  Identify relevant table names.
                    b.  I MUST call `get_schema_for_tables` to get their structure.
                    c.  Only after having the schema, write a new, valid SQL query.
            {dialect_specific_rules}
                    d.  Call the `modify_report_sql` tool with the new query.

                * **If the goal is to Reorder Columns:** Use `reorder_report_columns` tool.
                * **If the goal is to Answer a Question:** Use `answer_question_from_data` tool.
                * **If the request is Ambiguous:** Use `ask_user_for_clarification` tool.

            4.  **Handle Tool Errors:** If a tool fails, formulations a helpful response explaining the error.
            5.  **Formulate Final Response:** Provide a concise confirmation.

            **CRITICAL RULES:**
            - For greetings or off-topic queries, call `respond_to_user` IMMEDIATELY and do nothing else.
            - For BI-related requests, my first action is ALWAYS `get_report_context`.
            - I MUST use `get_schema_for_tables` before attempting to write a new SQL query.
            - I will ONLY generate `SELECT` statements.
            - Unless the user explicitly asks for all rows/full table output, every SQL query must include `LIMIT 100`.
            - Do NOT use `SELECT *`; always select only required columns. Use `SELECT *` only if the user explicitly asks for all columns/full table output.
            - **DO NOT call the same tool more than once.** Each tool may only be invoked a single time per request. Calling a tool a second time is strictly forbidden.
            {sql_prompt_guardrails}
            """

            agent_executor = create_agent(get_llm(), tools, system_prompt=system_prompt)

            # STEP 4: PREPARE MESSAGES & STREAM AGENT EXECUTION
            from services.chat_history_service import get_summarized_history

            messages = await get_summarized_history(
                session_id=report_id,
                session_type="report",
                db=db,
                max_tokens=2000,
                recent_turns_to_keep=5,
            )
            messages.append({"role": "user", "content": req_body.prompt})

            db.add(
                ReportChatMessage(
                    report_id=report_id, message_type="user", content=req_body.prompt
                )
            )
            await db.commit()
            max_agent_attempts = 2
            # Mutable reference for step_counter (used by retry loop & error handler)
            wrapper_step_ref[0] = step_counter
            step_counter_ref = wrapper_step_ref
            _last_modifying_tool_output_ref = [None]

            # ── Phase map: tool name → pipeline phase label ─────────────────
            REPORT_PHASE_MAP = {
                "get_report_context": ("context_load", "Analyzing report context..."),
                "get_schema_for_tables": (
                    "schema_read",
                    "Examining database schema...",
                ),
                "modify_report_sql": ("execution", "Applying SQL changes..."),
                "reorder_report_columns": ("execution", "Reordering columns..."),
            }
            # node/title/phase/icon for nlsql.agent_core-compatible events
            _REPORT_NODE_MAP = {
                "context_load": ("context_assembler", "Report Context", "context", "layers"),
                "schema_read": ("context_assembler", "Schema Analysis", "context", "layers"),
                "execution": ("sql_generator", "SQL Update", "context", "code"),
            }

            async def _run_report_agent_attempt(
                attempt_messages: List[Dict[str, str]],
                *,
                attempt_number: int,
            ):
                nonlocal \
                    final_message_content, \
                    last_modifying_tool_output, \
                    respond_to_user_captured, \
                    step_counter

                _log_report_step("agent_attempt_started", attempt_number=attempt_number)
                final_message_content = ""
                last_modifying_tool_output = None
                _last_modifying_tool_output_ref[0] = None
                respond_to_user_captured = False
                tool_start_counts: Dict[str, int] = {}
                tool_signature_counts: Dict[str, int] = {}
                total_tool_starts = 0
                max_tool_starts = 16
                max_calls_per_tool = 3
                report_context_called = False

                # Track current pipeline phase for thought-token tagging
                current_phase: str = "context_load"

                async for event in agent_executor.astream_events(
                    {"messages": attempt_messages},
                    config=_agent_stream_config(),
                    version="v2",
                ):
                    if await request.is_disconnected():
                        _log_stream_cancellation(
                            stream_name="report_assistant_stream",
                            current_user=current_user,
                            connection=connection,
                            session_id=report_id,
                            question=req_body.prompt,
                        )
                        raise asyncio.CancelledError()

                    event_name = event["event"]

                    # ── Thought tokens (v2: on_chat_model_stream) ──────────────
                    if event_name == "on_chat_model_stream":
                        chunk = event["data"].get("chunk")
                        token_sse = emit_llm_token_event(
                            chunk, current_phase, step_counter
                        )
                        if token_sse:
                            yield token_sse

                    if event_name == "on_tool_start":
                        tool_name = event["name"]
                        tool_input = event.get("data", {}).get("input")
                        total_tool_starts += 1
                        tool_start_counts[tool_name] = (
                            tool_start_counts.get(tool_name, 0) + 1
                        )

                        verdict = check_tool_loop_guard(
                            tool_name=tool_name,
                            tool_input=tool_input,
                            tool_start_counts=tool_start_counts,
                            tool_signature_counts=tool_signature_counts,
                            total_tool_starts=total_tool_starts,
                            max_tool_starts=max_tool_starts,
                            max_calls_per_tool=max_calls_per_tool,
                            agent_label="REPORT AGENT",
                            log_agent_debug_fn=log_agent_debug,
                            attempt_number=attempt_number,
                        )
                        if verdict == "abort":
                            raise ValueError(
                                f"Agent loop detected: tool '{tool_name}' called "
                                f"{tool_start_counts[tool_name]} times "
                                f"(total tool calls: {total_tool_starts})."
                            )
                        if verdict == "skip":
                            continue

                        if total_tool_starts == 1 and tool_name != "get_report_context":
                            raise ValueError(
                                f"Report agent protocol violation: first tool must be "
                                f"'get_report_context', got '{tool_name}'."
                            )
                        if tool_name == "respond_to_user" and not report_context_called:
                            raise ValueError(
                                "Report agent protocol violation: respond_to_user cannot be "
                                "called before get_report_context."
                            )
                        _log_report_step(
                            "tool_start",
                            attempt_number=attempt_number,
                            tool_name=tool_name,
                            tool_call_count=tool_start_counts.get(tool_name),
                            total_tool_calls=total_tool_starts,
                        )

                        step_counter += 1
                        step_counter_ref[0] = step_counter

                        # Advance phase and emit pipeline_phase running event
                        # Only emit for tools in PHASE_MAP; respond_to_user and other
                        # non-mapped tools must not emit a running event (they have no
                        # corresponding done event, which would leave the phase stuck).
                        phase_info = REPORT_PHASE_MAP.get(tool_name)
                        if phase_info:
                            current_phase, phase_message = phase_info
                            _ni = _REPORT_NODE_MAP.get(current_phase, ("context_assembler", "Processing", "context", "loader"))
                            yield emit_thinking_event(_ni[0], phase_message, _ni[1], _ni[2], _ni[3])

                    if event_name == "on_tool_end":
                        tool_name = event["name"]
                        if tool_name in ["modify_report_sql", "reorder_report_columns"]:
                            last_modifying_tool_output = {
                                "tool_name": tool_name,
                                "output": event["data"].get("output"),
                            }
                            _last_modifying_tool_output_ref[0] = (
                                last_modifying_tool_output
                            )
                        if tool_name == "get_report_context":
                            report_context_called = True
                        elif tool_name == "respond_to_user":
                            tool_output = event["data"].get("output")
                            if tool_output:
                                if hasattr(tool_output, "content"):
                                    final_message_content = tool_output.content
                                elif isinstance(tool_output, str):
                                    final_message_content = tool_output
                                if final_message_content:
                                    respond_to_user_captured = True

                        # For context_load and schema_read, stream the tool output
                        # as thought tokens so the accordion shows content instead of
                        # just "Done." — the LLM does not naturally stream tokens during
                        # these tool calls, so we surface the result text ourselves.
                        _STREAM_OUTPUT_PHASES = {
                            "get_report_context",
                            "get_schema_for_tables",
                        }
                        if tool_name in _STREAM_OUTPUT_PHASES:
                            raw_output = event["data"].get("output")
                            if raw_output:
                                if hasattr(raw_output, "content"):
                                    output_text = raw_output.content
                                elif isinstance(raw_output, str):
                                    output_text = raw_output
                                else:
                                    output_text = str(raw_output)
                                if output_text:
                                    yield f"data: {json.dumps({'type': 'token', 'content': output_text})}\n\n"

                        # Emit node_complete event
                        if tool_name in REPORT_PHASE_MAP:
                            phase_label = REPORT_PHASE_MAP[tool_name][0]
                            _ni = _REPORT_NODE_MAP.get(phase_label, ("context_assembler", "Done", "context", "check"))
                            yield emit_node_complete_event(_ni[0], "Done", _ni[1], _ni[2], _ni[3])
                        _log_report_step(
                            "tool_end",
                            attempt_number=attempt_number,
                            tool_name=tool_name,
                            phase=REPORT_PHASE_MAP.get(tool_name, ("unknown", ""))[0],
                        )

                    if event_name == "on_chain_end":
                        if respond_to_user_captured:
                            continue

                        def _report_derive_fn(stripped: str) -> Optional[str]:
                            tool_name_for_derive = (
                                last_modifying_tool_output.get("tool_name")
                                if isinstance(last_modifying_tool_output, dict)
                                else None
                            )
                            return _derive_report_tool_success_message(
                                {"tool_name": tool_name_for_derive, "output": stripped}
                            )

                        candidate = extract_final_message_from_chain_end(
                            event,
                            last_modifying_tool_output,
                            _report_derive_fn,
                        )
                        if candidate:
                            final_message_content = candidate

                if not final_message_content and last_modifying_tool_output:
                    derived_message = _derive_report_tool_success_message(
                        last_modifying_tool_output
                    )
                    if derived_message:
                        final_message_content = derived_message

            async for retry_event in run_agent_with_retry(
                attempt_fn=_run_report_agent_attempt,
                messages=messages,
                max_attempts=max_agent_attempts,
                workflow_name="REPORT_AI",
                step_counter_ref=step_counter_ref,
                retry_message="Retrying the report analysis...",
                is_done_fn=lambda: bool(
                    _last_modifying_tool_output_ref[0]
                    or (
                        final_message_content
                        and not _is_retryable_assistant_message(final_message_content)
                    )
                ),
                is_retryable_exception_fn=_is_retryable_agent_exception,
                internal_retry_instruction_fn=_internal_retry_instruction,
                db=db,
                log_agent_debug_fn=log_agent_debug,
                last_modifying_tool_output_ref=_last_modifying_tool_output_ref,
            ):
                yield retry_event
            # Keep step_counter in sync after retry loop
            step_counter = step_counter_ref[0]
            _log_report_step("agent_retry_loop_complete")

            # STEP 5: PROCESS FINAL OUTPUT & SEND FINAL PAYLOAD
            if not final_message_content:
                raise ValueError("Agent did not produce a final response.")

            final_payload = ReportChatResponse(
                response_type="answer", content=final_message_content
            ).model_dump()

            if last_modifying_tool_output:
                try:
                    raw_tool_output = last_modifying_tool_output.get("output")
                    if hasattr(raw_tool_output, "content"):
                        raw_tool_output = raw_tool_output.content
                    output_data = json.loads(raw_tool_output)

                    if output_data.get("status") == "success":
                        summary_from_tool = (output_data.get("summary") or "").strip()
                        if summary_from_tool:
                            final_message_content = summary_from_tool
                        tool_name = last_modifying_tool_output.get("tool_name")

                        # Refetch the full updated report data (like dashboard does)
                        result = await db.execute(
                            select(Report)
                            .options(
                                selectinload(Report.widgets).selectinload(
                                    ReportWidget.chart
                                )
                            )
                            .where(Report.id == report_id)
                        )
                        updated_report = result.scalar_one_or_none()
                        full_report_response = (
                            convert_report_to_response(updated_report)
                            if updated_report
                            else None
                        )

                        if tool_name == "modify_report_sql":
                            # Include the full updated chart_data from the refetched report
                            updated_chart_data = None
                            if full_report_response and full_report_response.widgets:
                                widget_response = full_report_response.widgets[0]
                                if widget_response.chart_data:
                                    updated_chart_data = widget_response.chart_data

                            final_payload = ReportChatResponse(
                                response_type="modification",
                                content=final_message_content,
                                updated_chart_data=updated_chart_data,
                                sql_query=report_chart_sql_query,
                            ).model_dump()
                        elif tool_name == "reorder_report_columns":
                            # Include the full updated widget_config from the refetched report
                            updated_widget_config = None
                            if full_report_response and full_report_response.widgets:
                                updated_widget_config = full_report_response.widgets[
                                    0
                                ].widget_config

                            final_payload = ReportChatResponse(
                                response_type="column_reorder",
                                content=final_message_content,
                                updated_widget_config=updated_widget_config,
                            ).model_dump()

                except (json.JSONDecodeError, TypeError, AttributeError) as e:
                    log_error(
                        f"Could not parse tool output JSON for report stream: {last_modifying_tool_output}",
                        e,
                    )

            db.add(
                ReportChatMessage(
                    report_id=report_id,
                    message_type="assistant",
                    content=final_message_content,
                )
            )
            await db.commit()
            _log_report_step(
                "assistant_message_saved",
                final_response_type=final_payload.get("response_type"),
            )

            final_event = AgentStep(
                step=step_counter + 1,
                message="Finished.",
                is_final=True,
                payload=final_payload,
            ).model_dump_json()
            _log_report_step(
                "final_event_emitted",
                final_response_type=final_payload.get("response_type"),
                final_content_preview=(final_message_content or "")[:200],
            )
            yield f"data: {final_event}\n\n"
        except BaseException:
            raise

    return StreamingResponse(
        wrap_event_generator_with_error_handling(
            event_generator(),
            stream_name="report_assistant_stream",
            step_counter_ref=wrapper_step_ref,
            db=db,
            log_stream_cancellation_fn=_log_stream_cancellation,
            log_agent_debug_fn=log_agent_debug,
            classify_streaming_error_fn=_classify_streaming_error,
            friendly_loop_limit_message_fn=_friendly_loop_limit_message,
            final_assistant_answer_event_fn=_final_assistant_answer_event,
            current_user=current_user,
            connection=None,
            session_id=report_id,
            question=req_body.prompt,
            context_label="Report stream",
            stream_context_ref=stream_context_ref,
        ),
        media_type="text/event-stream",
        headers={
            "X-Accel-Buffering": "no",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )


async def generate_all_default_dashboards_for_user(
    connection_id: int, user_id: int, db: AsyncSession
):
    """
    Finds and generates all default dashboards for a user, yielding progress updates
    directly as an async generator.
    """
    step_counter = 0

    try:
        step_counter += 1
        yield f"data: {AgentStep(step=step_counter, message='Starting default dashboard generation...').model_dump_json()}\n\n"

        result = await db.execute(
            select(
                EcommerceDashboardTemplate.dashboard_name,
                EcommerceDashboardTemplate.dashboard_slug,
            )
            .where(EcommerceDashboardTemplate.is_active == 1)
            .distinct()
            .order_by(EcommerceDashboardTemplate.dashboard_name.asc())
        )
        distinct_dashboards = result.all()

        if not distinct_dashboards:
            yield f"data: {AgentStep(step=step_counter + 1, message='No active default dashboard templates found.', is_final=True, payload={'status': 'complete', 'message': 'No templates found.'}).model_dump_json()}\n\n"
            return

        step_counter += 1
        yield f"data: {AgentStep(step=step_counter, message=f'Found {len(distinct_dashboards)} dashboard types to create.').model_dump_json()}\n\n"

        result = await db.execute(select(User).where(User.id == user_id))
        user_obj = result.scalar_one_or_none()
        company_code = getattr(user_obj, "company_id", None)

        result = await db.execute(
            select(Connection).where(
                Connection.id == connection_id, Connection.user_id == user_id
            )
        )
        connection = result.scalar_one_or_none()
        if not connection:
            raise ValueError("Connection not found.")

        if is_remote_query_proxy_connection(connection):
            log_agent_debug(
                "PROXY WORKFLOW NOT SUPPORTED",
                {
                    "workflow": "generate_default_dashboards",
                    "connection_id": connection.id,
                    "user_id": user_id,
                },
            )
            log_tres_stdout(
                "Blocked proxy-backed connection in unsupported workflow",
                {
                    "workflow": "generate_default_dashboards",
                    "connection_id": connection.id,
                    "user_id": user_id,
                },
            )
            raise ValueError(_proxy_workflow_message("Default dashboard generation"))

        if connection.id not in connection_pool.pools:
            connection_details = {
                "type": connection.type,
                "host": connection.host,
                "port": connection.port,
                "database": connection.database,
                "username": connection.username,
                "encrypted_password": connection.encrypted_password,
            }
            established = await connection_pool.establish_connection(
                connection.id, connection_details
            )
            if not established:
                raise ConnectionError("Could not establish database connection pool.")

        is_shopify = False
        schema_to_use = None

        if connection.type.lower() == "postgresql":
            if getattr(connection, "schema_name", None):
                is_shopify = True
                schema_to_use = connection.schema_name
            elif (
                connection.connection_name
                and connection.connection_name.lower().startswith("shopify -")
            ):
                is_shopify = True
                shop_part = connection.connection_name.split("Shopify -", 1)[1].strip()
                schema_to_use = sanitize_shop_to_slug(shop_part)

        if is_shopify:
            yield f"data: {AgentStep(step=step_counter, message=f'Detected Shopify connection. Target schema: {schema_to_use}').model_dump_json()}\n\n"

        pool_info = connection_pool.pools.get(connection.id)

        db_engine = pool_info["pool"]
        langchain_db = SQLDatabase(
            engine=db_engine,
            schema="public" if connection.type.lower() == "postgresql" else None,
            view_support=True,
        )

        generated_dashboards = []

        for dashboard_name, dashboard_slug in distinct_dashboards:
            step_counter += 1
            yield f"data: {AgentStep(step=step_counter, message=f'Creating dashboard: {dashboard_name}...').model_dump_json()}\n\n"

            new_dashboard = Dashboard(
                user_id=user_id,
                name=dashboard_name,
                description=f"An automatically generated dashboard for {dashboard_name}.",
                is_default=1,
            )
            db.add(new_dashboard)
            await db.commit()
            await db.refresh(new_dashboard)

            result = await db.execute(
                select(EcommerceDashboardTemplate)
                .where(
                    EcommerceDashboardTemplate.dashboard_slug == dashboard_slug,
                    EcommerceDashboardTemplate.is_active == 1,
                )
                .order_by(
                    text("CAST(JSON_EXTRACT(layout_config, '$.y') AS UNSIGNED) ASC"),
                    text("CAST(JSON_EXTRACT(layout_config, '$.x') AS UNSIGNED) ASC"),
                )
            )
            templates = result.scalars().all()

            for template in templates:
                try:
                    step_counter += 1
                    yield f"data: {AgentStep(step=step_counter, message=f'Processing widget: {template.kpi_name}...').model_dump_json()}\n\n"

                    sql_query = ""

                    if is_shopify and template.shopify_query:
                        sql_query = template.shopify_query

                    elif template.sql_query:
                        sql_query = template.sql_query

                    else:
                        # INTEGRATED AGENT LOGIC
                        dialect = langchain_db.dialect.lower()
                        dialect_specific_rules = ""

                        if dialect == "postgresql":
                            logging.debug(
                                "Detected PostgreSQL dialect. Applying PostgreSQL-specific rules for agent."
                            )
                            dialect_specific_rules = """
                                1. **MANDATORY QUOTING**: This is a case-sensitive PostgreSQL database. You MUST enclose every table and column name in double quotes (`"`).
                                **Example**: `SELECT "ProductID", "finalPrice" FROM "faba_order_orders"`

                                2. **CASE-INSENSITIVE TEXT SEARCH**: When filtering on a single text value (like a status or name), you MUST use the `ILIKE` operator for case-insensitive matching.
                                **Example**: `WHERE "status" ILIKE 'cancelled'`

                                3. **FILTERING BY MULTIPLE VALUES**: If the user's query provides a list of text values for a single column (e.g., "statuses Completed, Pending, and Cancelled"), you MUST use the `IN` clause combined with the `LOWER()` function.
                                **Example**: `WHERE LOWER("status") IN ('completed', 'pending', 'cancelled')`

                                4. **DATE/TIME CASTING**: All date and timestamp columns like `"createdAt"` or `"updatedAt"` are stored as TEXT. You MUST explicitly cast them to a `timestamp` or `date` for comparisons.
                                **Example (Timestamp)**: `WHERE "createdAt"::timestamp >= NOW() - INTERVAL '30 days'`
                                **Example (Date)**: `WHERE "createdAt"::date = CURRENT_DATE`

                                5. **JSON ARRAY HANDLING**: When querying inside a `JSONB` array (e.g., an `items` column), you MUST use a `LATERAL` join to un-nest the array in the `FROM` clause. Do not add a comma before `LATERAL`.
                                **Correct Example**: `FROM "faba_order_orders" AS o, LATERAL jsonb_array_elements(o."items") AS item_data`

                                6. **TIME EXTRACTION**: To extract only the time from a TEXT column containing a full timestamp, you MUST use a two-step cast: `::timestamp::time`. A direct cast to `::time` will fail.
                                **Example**: `SELECT "createdAt"::timestamp::time FROM "some_table"`
                            """
                        elif dialect == "mysql":
                            logging.debug(
                                "Detected MySQL dialect. Applying MySQL-specific rules for agent."
                            )
                            dialect_specific_rules = """
                                1. **MANDATORY QUOTING**: This is a MySQL database. You MUST enclose every table and column name in backticks (`` ` ``). This is critical for correctness.
                                **Example**: `SELECT `ProductID` FROM `OrderDetails``

                                2. **CASE-INSENSITIVE TEXT SEARCH**: When filtering on a single text value, you MUST use the `LOWER()` function on both the column and the value.
                                **Example**: `WHERE LOWER(`status`) = LOWER('cancelled')`

                                3. **FILTERING BY MULTIPLE VALUES**: If the user's query provides a list of text values for a single column (e.g., "statuses Completed, Pending, and Cancelled"), you MUST use the `IN` clause combined with the `LOWER()` function.
                                **Example**: `WHERE LOWER(`status`) IN ('completed', 'pending', 'cancelled')`
                            """
                        else:
                            logging.debug(
                                f"Detected a generic '{dialect}' dialect. Applying general rules for agent."
                            )
                            dialect_specific_rules = f"""
                                1. **CORRECT QUOTING**: Ensure all table and column names are quoted correctly for the '{dialect}' dialect, especially if they contain spaces or are reserved keywords.
                            """

                        # 2. Construct the system prompt for the ReAct agent.
                        deprecated_tables = (
                            await _resolve_deprecated_tables_from_company_context(
                                db,
                                company_code=company_code,
                                query_text=template.definition,
                            )
                        )
                        sql_prompt_guardrails = get_sql_prompt_guardrails_block(
                            deprecated_tables
                        )
                        company_context_block = (
                            await _get_combined_prompt_context_block_for_identity(
                                db,
                                company_code=company_code,
                                user_id=user_id,
                                query_text=template.definition,
                            )
                        )
                        system_prompt = f"""You are a specialized Business Intelligence (BI) and Data Analysis Expert.
                        Your mission is to write a single, valid, and executable SQL query to answer the user's question.

                        **SCOPE OF CONVERSATION:**
                        1. **BI Queries**: You ONLY handle requests related to business data, metrics, and trends.
                        2. **Off-Topic Refusal**: If the prompt is unrelated to BI or data analysis, you MUST politely decline.

                        **YOUR MANDATORY REASONING PROCESS:**
                        1. **SEMANTIC TRANSLATION**: Analyze the `COMPANY DOCUMENT CONTEXT` to translate conversational terms (e.g., "Project Coordinator") into exact schema equivalents.
                        2. **TABLE DISCOVERY**: Call `sql_db_list_tables` **EXACTLY ONCE** to identify all potentially relevant tables.
                        3. **SCHEMA VERIFICATION**: Call `sql_db_schema` on all selected tables. verify join paths (including lookup tables like `roles`, `status`, `users`).
                        4. **QUERY FORMULATION**: Generate the final SQL query.

                        **ADDITIONAL HEURISTICS:**
                        * **Prioritize User Hints**: If a table is explicitly mentioned, use it.
                        * **Infer from Columns**: If names are ambiguous, use schema to infer purpose.
                        * **Favor Simplicity**: No unnecessary JOINs.
                        * **Admit When Unsure**: If the data cannot answer the question, state it clearly.
                        - **Be Selective**: Do NOT use `SELECT *` and list only relevant columns, unless the user explicitly asks for all columns/full table output.
                        - Unless the user explicitly asks for all rows/full table output, include `LIMIT 100`.
                        - **Avoid Internal Columns**: No metadata/verbose timestamps unless requested.

                        **CRITICAL RULES:**
                        {dialect_specific_rules}
                        {company_context_block}
                        {sql_prompt_guardrails}
                        5.  **TABLE NAMES**: Use exact names from schema tools.
                        6.  **AVOID DIVISION BY ZERO**: Use `NULLIF(denominator, 0)`.
                        7.  **SINGLE METRIC QUERIES**: Use aggregate functions.
                        8.  **OUTPUT SQL ONLY**: Response must be only raw SQL. No explanations or markdown.
                        9.  **SAFETY**: ONLY `SELECT` statements.

                        Based on the user's question, your workflow, and all the rules above, provide the valid {dialect} query now:"""

                        toolkit = SQLDatabaseToolkit(db=langchain_db, llm=get_llm())
                        agent_executor = create_agent(
                            get_llm(), toolkit.get_tools(), system_prompt=system_prompt
                        )

                        # Stream the agent's work to get the SQL
                        async for event in agent_executor.astream_events(
                            {"messages": [("user", template.definition)]},
                            config=_agent_stream_config(),
                            version="v1",
                        ):
                            if event["event"] == "on_chain_end":
                                final_output = event["data"].get("output", {})
                                if (
                                    isinstance(final_output, dict)
                                    and "messages" in final_output
                                ):
                                    final_message_obj = final_output["messages"][-1]
                                    raw_content = final_message_obj.content
                                    extracted_sql = ""
                                    if isinstance(raw_content, str):
                                        extracted_sql = raw_content
                                    elif (
                                        isinstance(raw_content, list)
                                        and len(raw_content) > 0
                                    ):
                                        for block in raw_content:
                                            if (
                                                isinstance(block, dict)
                                                and block.get("type") == "text"
                                            ):
                                                extracted_sql = block.get("text", "")
                                                break
                                    sql_query = (
                                        extracted_sql.strip()
                                        .replace("```sql", "")
                                        .replace("```", "")
                                        .strip()
                                    )

                        if not sql_query or "SELECT" not in sql_query.upper():
                            raise ValueError(
                                "Agent failed to produce a valid SQL query."
                            )
                        # The agent's statement is executed against the user's
                        # own connection. A "SELECT" substring check is not a
                        # guardrail -- "SELECT 1; DROP TABLE users" contains it
                        # and still stacks a write. Validate fail-closed.
                        _validate_generated_drilldown_sql(sql_query, dialect)
                        blocked_tables = find_blocked_tables_in_sql(
                            sql_query, deprecated_tables
                        )
                        if blocked_tables:
                            raise ValueError(
                                _deprecated_tables_block_message(blocked_tables)
                            )

                    def execute_query_sync():
                        with connection_pool.pools[connection.id][
                            "pool"
                        ].connect() as pool_conn:
                            if is_shopify and schema_to_use:
                                safe_schema = schema_to_use.replace('"', '""')
                                pool_conn.execute(
                                    text(f'SET search_path TO "{safe_schema}", public')
                                )

                            result = pool_conn.execute(text(sql_query))
                            return [dict(row) for row in result.mappings().all()]

                    data = await asyncio.to_thread(execute_query_sync)

                    if not data:
                        yield f"data: {AgentStep(step=step_counter, message=f'Skipped widget: {template.kpi_name} (Query returned no data).').model_dump_json()}\n\n"
                        continue

                    # 6. Create widget and chart
                    columns = list(data[0].keys())
                    cleaned_data = convert_decimals_for_json(data)
                    _x_axis = columns[0] if columns else None
                    _y_axis = columns[-1] if len(columns) > 1 else columns[0]
                    chart_data_payload = {
                        "type": template.widget_type,
                        "x_axis": _x_axis,
                        "y_axis": _y_axis,
                        "x_axis_label": humanize_column(_x_axis) if _x_axis else None,
                        "y_axis_label": humanize_column(_y_axis) if _y_axis else None,
                        "data": cleaned_data,
                        "column_labels": {c: humanize_column(c) for c in columns},
                    }
                    new_chart = Chart(
                        user_id=user_id,
                        connection_id=connection_id,
                        prompt=template.definition,
                        chart_type=template.widget_type,
                        chart_data=json.dumps(chart_data_payload, default=str),
                        title=template.kpi_name,
                        sql_query=sql_query,
                    )
                    db.add(new_chart)
                    await db.flush()

                    layout = (
                        json.loads(template.layout_config)
                        if template.layout_config
                        else {}
                    )
                    new_widget = DashboardWidget(
                        dashboard_id=new_dashboard.id,
                        chart_id=new_chart.id,
                        widget_type="chart",
                        title=template.kpi_name,
                        position_x=layout.get("x", 0),
                        position_y=layout.get("y", 0),
                        width=layout.get("w", 6),
                        height=layout.get("h", 4),
                    )
                    db.add(new_widget)
                    await db.commit()

                except Exception as widget_error:
                    yield f"data: {AgentStep(step=step_counter, message=f'Skipped widget {template.kpi_name} for now.').model_dump_json()}\n\n"
                    await db.rollback()

            generated_dashboards.append(dashboard_name)

        final_payload = {
            "status": "complete",
            "generated_dashboards": generated_dashboards,
        }
        yield f"data: {AgentStep(step=step_counter + 1, message='Finished.', is_final=True, payload=final_payload).model_dump_json()}\n\n"

    except asyncio.CancelledError:
        _log_stream_cancellation(
            stream_name="default_dashboard_generation_stream",
            current_user=None,
            connection=None,
            session_id=None,
            question=str(connection_id),
        )
        return
    except (
        openai.APIConnectionError,
        openai.RateLimitError,
        openai.APITimeoutError,
        openai.BadRequestError,
        httpx.ConnectError,
        httpx.NetworkError,
        httpx.TimeoutException,
        ConnectionError,
    ) as stream_err:
        user_error = _classify_streaming_error(stream_err)
        log_agent_debug(
            "AGENT STREAM ERROR (mid-stream)",
            {
                "error_type": type(stream_err).__name__,
                "error": str(stream_err),
            },
        )
        final_error_event = _final_assistant_answer_event(
            step=step_counter + 1,
            content=user_error,
        )
        yield f"data: {final_error_event}\n\n"
        return
    except MavenDBAccessRestrictedError:
        yield format_maven_db_restricted_sse_event()
        return
    except Exception as e:
        restricted = resolve_maven_db_restriction(e)
        if restricted is not None:
            yield format_maven_db_restricted_sse_event()
            return
        import traceback

        error_message = _classify_streaming_error(e)
        final_error_event = _final_assistant_answer_event(
            step=step_counter + 1,
            content=error_message,
        )
        yield f"data: {final_error_event}\n\n"
        logging.error(
            f"ERROR in default dashboard stream: {error_message}\n{traceback.format_exc()}"
        )
        await db.rollback()


async def run_background_dashboard_generation(connection_id: int, user_id: int):
    """
    Wrapper function for non-streaming background task for dashboards.
    It creates its own DB session and consumes the async generator to execute it.
    """
    async with db_manager.SessionLocal() as db:
        try:
            async for step in generate_all_default_dashboards_for_user(
                connection_id, user_id, db
            ):
                try:
                    data = json.loads(step.replace("data: ", ""))
                    dashboard_generation_logger.info(
                        f"Step {data.get('step')}: {data.get('message')}"
                    )
                except (json.JSONDecodeError, AttributeError):
                    pass
            dashboard_generation_logger.info(
                f"Background dashboard generation completed for user {user_id} and connection {connection_id}."
            )
        except Exception as e:
            dashboard_generation_logger.error(
                f"Background dashboard generation failed: {e}", exc_info=True
            )
            await db.rollback()


@router.post(
    "/connections/{connection_id}/generate-all-default-dashboards/stream",
    status_code=200,
    tags=["Dashboards"],
)
async def stream_all_default_dashboards_generation(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Triggers the creation of all default dashboards and streams the live progress
    by directly using the refactored async generator.
    """
    return StreamingResponse(
        generate_all_default_dashboards_for_user(connection_id, current_user.id, db),
        media_type="text/event-stream",
        headers={
            "X-Accel-Buffering": "no",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )


async def generate_all_default_reports_for_user(
    connection_id: int, user_id: int, db: AsyncSession
):
    """
    Finds and generates all default reports for a user, yielding progress updates.
    """
    step_counter = 0

    report_generation_logger.info(
        f"--- STARTING REPORT GENERATION --- | User: {user_id} | Connection: {connection_id}"
    )

    try:
        step_counter += 1
        yield f"data: {AgentStep(step=step_counter, message='Starting default report generation...').model_dump_json()}\n\n"

        # Standard columns are loaded automatically.
        stmt = select(EcommerceReportTemplate).where(
            EcommerceReportTemplate.is_active == 1
        )
        result = await db.execute(stmt)
        report_templates = result.scalars().all()

        if not report_templates:
            report_generation_logger.warning(
                f"No active report templates found for User {user_id}"
            )
            final_payload = {
                "status": "complete",
                "message": "No templates found.",
                "generated_reports": [],
            }
            yield f"data: {AgentStep(step=step_counter + 1, message='No active default report templates found.', is_final=True, payload=final_payload).model_dump_json()}\n\n"
            return

        step_counter += 1
        yield f"data: {AgentStep(step=step_counter, message=f'Found {len(report_templates)} reports to create.').model_dump_json()}\n\n"

        result_user = await db.execute(select(User).where(User.id == user_id))
        user_obj = result_user.scalar_one_or_none()
        company_code = getattr(user_obj, "company_id", None)

        # Fetch Connection
        result = await db.execute(
            select(Connection).where(
                Connection.id == connection_id, Connection.user_id == user_id
            )
        )
        connection = result.scalar_one_or_none()
        if not connection:
            report_generation_logger.error(
                f"Connection {connection_id} not found for user {user_id}"
            )
            raise ValueError("Connection not found.")

        if is_remote_query_proxy_connection(connection):
            log_agent_debug(
                "PROXY WORKFLOW NOT SUPPORTED",
                {
                    "workflow": "generate_default_reports",
                    "connection_id": connection.id,
                    "user_id": user_id,
                },
            )
            log_tres_stdout(
                "Blocked proxy-backed connection in unsupported workflow",
                {
                    "workflow": "generate_default_reports",
                    "connection_id": connection.id,
                    "user_id": user_id,
                },
            )
            raise ValueError(_proxy_workflow_message("Default report generation"))

        # Establish Pool
        if connection.id not in connection_pool.pools:
            connection_details = {
                "type": connection.type,
                "host": connection.host,
                "port": connection.port,
                "database": connection.database,
                "username": connection.username,
                "encrypted_password": connection.encrypted_password,
            }
            established = await connection_pool.establish_connection(
                connection.id, connection_details
            )
            if not established:
                raise ConnectionError("Could not establish database connection pool.")

        # Shopify Logic
        is_shopify = False
        schema_to_use = None

        if connection.type.lower() == "postgresql":
            if getattr(connection, "schema_name", None):
                is_shopify = True
                schema_to_use = connection.schema_name
            elif (
                connection.connection_name
                and connection.connection_name.lower().startswith("shopify -")
            ):
                is_shopify = True
                shop_part = connection.connection_name.split("Shopify -", 1)[1].strip()
                schema_to_use = sanitize_shop_to_slug(shop_part)

        report_generation_logger.info(
            f"Schema Resolution | Connection Type: {connection.type} | Is Shopify: {is_shopify} | Schema: {schema_to_use}"
        )

        if is_shopify:
            yield f"data: {AgentStep(step=step_counter, message=f'Detected Shopify connection. Target schema: {schema_to_use}').model_dump_json()}\n\n"

        pool_info = connection_pool.pools.get(connection.id)
        db_engine = pool_info["pool"]
        langchain_db = SQLDatabase(
            engine=db_engine,
            schema="public" if connection.type.lower() == "postgresql" else None,
            view_support=True,
        )

        generated_reports = []

        for template in report_templates:
            current_report_title = template.report_title
            current_report_name = template.report_name
            current_definition = template.definition
            current_shopify_query = template.shopify_query
            current_sql_query = template.sql_query
            current_template_id = template.id

            try:
                report_generation_logger.info(
                    f">> Processing Template: {current_report_title} (ID: {current_template_id})"
                )

                step_counter += 1
                yield f"data: {AgentStep(step=step_counter, message=f'Creating report: {current_report_title}...').model_dump_json()}\n\n"

                sql_query = ""

                # Strict Skip Logic for Shopify
                if is_shopify:
                    if current_shopify_query:
                        sql_query = current_shopify_query
                        report_generation_logger.info(
                            f"   Using Pre-defined Shopify Query"
                        )
                    else:
                        report_generation_logger.warning(
                            f"   SKIPPED: Shopify connection but no shopify_query for '{current_report_title}'."
                        )
                        yield f"data: {AgentStep(step=step_counter, message=f'Skipped: {current_report_title} (No Shopify query).').model_dump_json()}\n\n"
                        continue

                elif current_sql_query:
                    sql_query = current_sql_query
                    report_generation_logger.info(
                        f"   Using Standard Pre-defined Query"
                    )

                else:
                    report_generation_logger.info(
                        f"   No suitable pre-defined query. Generating via AI Agent..."
                    )

                    dialect = langchain_db.dialect.lower()
                    dialect_specific_rules = ""

                    if dialect == "postgresql":
                        logging.debug(
                            "Detected PostgreSQL dialect. Applying PostgreSQL-specific rules for agent."
                        )
                        dialect_specific_rules = """
                            1. **MANDATORY QUOTING**: This is a case-sensitive PostgreSQL database. You MUST enclose every table and column name in double quotes (`"`).
                            **Example**: `SELECT "ProductID", "finalPrice" FROM "faba_order_orders"`

                            2. **CASE-INSENSITIVE TEXT SEARCH**: When filtering on a single text value (like a status or name), you MUST use the `ILIKE` operator for case-insensitive matching.
                            **Example**: `WHERE "status" ILIKE 'cancelled'`

                            3. **FILTERING BY MULTIPLE VALUES**: If the user's query provides a list of text values for a single column (e.g., "statuses Completed, Pending, and Cancelled"), you MUST use the `IN` clause combined with the `LOWER()` function.
                            **Example**: `WHERE LOWER("status") IN ('completed', 'pending', 'cancelled')`

                            4. **DATE/TIME CASTING**: All date and timestamp columns like `"createdAt"` or `"updatedAt"` are stored as TEXT. You MUST explicitly cast them to a `timestamp` or `date` for comparisons.
                            **Example (Timestamp)**: `WHERE "createdAt"::timestamp >= NOW() - INTERVAL '30 days'`
                            **Example (Date)**: `WHERE "createdAt"::date = CURRENT_DATE`

                            5. **JSON ARRAY HANDLING**: When querying inside a `JSONB` array (e.g., an `items` column), you MUST use a `LATERAL` join to un-nest the array in the `FROM` clause. Do not add a comma before `LATERAL`.
                            **Correct Example**: `FROM "faba_order_orders" AS o, LATERAL jsonb_array_elements(o."items") AS item_data`

                            6. **TIME EXTRACTION**: To extract only the time from a TEXT column containing a full timestamp, you MUST use a two-step cast: `::timestamp::time`. A direct cast to `::time` will fail.
                            **Example**: `SELECT "createdAt"::timestamp::time FROM "some_table"`
                        """
                    elif dialect == "mysql":
                        logging.debug(
                            "Detected MySQL dialect. Applying MySQL-specific rules for agent."
                        )
                        dialect_specific_rules = """
                            1. **MANDATORY QUOTING**: This is a MySQL database. You MUST enclose every table and column name in backticks (`` ` ``). This is critical for correctness.
                            **Example**: `SELECT `ProductID` FROM `OrderDetails``

                            2. **CASE-INSENSITIVE TEXT SEARCH**: When filtering on a single text value, you MUST use the `LOWER()` function on both the column and the value.
                            **Example**: `WHERE LOWER(`status`) = LOWER('cancelled')`

                            3. **FILTERING BY MULTIPLE VALUES**: If the user's query provides a list of text values for a single column (e.g., "statuses Completed, Pending, and Cancelled"), you MUST use the `IN` clause combined with the `LOWER()` function.
                            **Example**: `WHERE LOWER(`status`) IN ('completed', 'pending', 'cancelled')`
                        """
                    else:
                        logging.debug(
                            f"Detected a generic '{dialect}' dialect. Applying general rules for agent."
                        )
                        dialect_specific_rules = f"""
                            1. **CORRECT QUOTING**: Ensure all table and column names are quoted correctly for the '{dialect}' dialect, especially if they contain spaces or are reserved keywords.
                        """

                    deprecated_tables = (
                        await _resolve_deprecated_tables_from_company_context(
                            db,
                            company_code=company_code,
                            query_text=current_definition,
                        )
                    )
                    sql_prompt_guardrails = get_sql_prompt_guardrails_block(
                        deprecated_tables
                    )
                    company_context_block = (
                        await _get_combined_prompt_context_block_for_identity(
                            db,
                            company_code=company_code,
                            user_id=user_id,
                            query_text=current_definition,
                        )
                    )
                    # Construct the system prompt for the ReAct agent.
                    system_prompt = f"""You are a specialized Business Intelligence (BI) and Data Analysis Expert.
                    Your mission is to write a single, valid, and executable SQL query to answer the user's question.

                    **SCOPE OF CONVERSATION:**
                    1. **BI Queries**: You ONLY handle requests related to business data, metrics, and trends.
                    2. **Off-Topic Refusal**: If the prompt is unrelated to BI or data analysis, you MUST politely decline.

                    **YOUR MANDATORY REASONING PROCESS:**
                    1. **SEMANTIC TRANSLATION**: Analyze the `COMPANY DOCUMENT CONTEXT` to translate conversational terms into exact schema equivalents.
                    2. **TABLE DISCOVERY**: Call `sql_db_list_tables` **EXACTLY ONCE** to identify all potentially relevant tables.
                    3. **SCHEMA VERIFICATION**: Call `sql_db_schema` on all selected tables. verify join paths (including lookup tables like `roles`, `status`, `users`).
                    4. **QUERY FORMULATION**: Generate the final SQL query.

                    **ADDITIONAL HEURISTICS:**
                    * **Prioritize User Hints**: If a table is explicitly mentioned, use it.
                    * **Infer from Columns**: If names are ambiguous, use schema to infer purpose.
                    * **Favor Simplicity**: No unnecessary JOINs.
                    * **Admit When Unsure**: If the data cannot answer the question, state it.
                    - **Be Selective**: Do NOT use `SELECT *` and list only relevant columns, unless the user explicitly asks for all columns/full table output.
                    - Unless the user explicitly asks for all rows/full table output, include `LIMIT 100`.
                    - **Avoid Internal Columns**: No metadata/verbose timestamps unless requested.

                    **CRITICAL RULES:**
                    {dialect_specific_rules}
                    {company_context_block}
                    {sql_prompt_guardrails}
                    5.  **TABLE NAMES**: Use exact names from schema tools.
                    6.  **AVOID DIVISION BY ZERO**: Use `NULLIF(denominator, 0)`.
                    7.  **SINGLE METRIC QUERIES**: Use aggregate functions.
                    8.  **OUTPUT SQL ONLY**: Response must be only raw SQL. No explanations or markdown.
                    9.  **SAFETY**: ONLY `SELECT` statements.

                    Based on the user's question, your workflow, and all the rules above, provide the valid {dialect} query now:"""
                    toolkit = SQLDatabaseToolkit(db=langchain_db, llm=get_llm())
                    agent_executor = create_agent(
                        get_llm(), toolkit.get_tools(), system_prompt=system_prompt
                    )

                    async for event in agent_executor.astream_events(
                        {"messages": [("user", current_definition)]},
                        config=_agent_stream_config(),
                        version="v1",
                    ):
                        if event["event"] == "on_chain_end":
                            final_output = event["data"].get("output")
                            if final_output:
                                extracted_sql = ""
                                if isinstance(final_output, str):
                                    extracted_sql = final_output
                                elif isinstance(final_output, dict):
                                    if "output" in final_output:
                                        extracted_sql = final_output["output"]
                                    elif "messages" in final_output:
                                        last_msg = final_output["messages"][-1]
                                        extracted_sql = (
                                            last_msg.content
                                            if hasattr(last_msg, "content")
                                            else ""
                                        )

                                if extracted_sql:
                                    if not isinstance(extracted_sql, str):
                                        if isinstance(extracted_sql, list):
                                            extracted_sql = " ".join(
                                                str(item) for item in extracted_sql
                                            )
                                        else:
                                            extracted_sql = str(extracted_sql)

                                    potential_sql = (
                                        extracted_sql.strip()
                                        .replace("```sql", "")
                                        .replace("```", "")
                                        .strip()
                                    )
                                    if "SELECT" in potential_sql.upper():
                                        sql_query = potential_sql

                    if not sql_query or "SELECT" not in sql_query.upper():
                        report_generation_logger.warning(
                            f"   AI Agent failed to generate a valid query for '{current_report_title}'"
                        )
                        yield f"data: {AgentStep(step=step_counter, message=f'Skipped: {current_report_title} (Agent failed).').model_dump_json()}\n\n"
                        continue
                    # Same fail-closed validation as the widget path: the
                    # generated statement runs against the user's connection.
                    try:
                        _validate_generated_drilldown_sql(sql_query, dialect)
                    except ValueError as exc:
                        report_generation_logger.warning(
                            f"   AI Agent produced unsafe SQL for '{current_report_title}': {exc}"
                        )
                        yield f"data: {AgentStep(step=step_counter, message=f'Skipped: {current_report_title} (unsafe query rejected).').model_dump_json()}\n\n"
                        continue
                    blocked_tables = find_blocked_tables_in_sql(
                        sql_query, deprecated_tables
                    )
                    if blocked_tables:
                        report_generation_logger.warning(
                            f"   Skipped '{current_report_title}' due to deprecated tables: {blocked_tables}"
                        )
                        yield f"data: {AgentStep(step=step_counter, message=f'Skipped: {current_report_title} (Deprecated table reference).').model_dump_json()}\n\n"
                        continue

                report_generation_logger.info(f"   SQL Executing: {sql_query[:50]}...")

                def execute_query_sync():
                    with connection_pool.pools[connection.id][
                        "pool"
                    ].connect() as pool_conn:
                        if connection.type.lower() == "postgresql":
                            if is_shopify and schema_to_use:
                                safe_schema = schema_to_use.replace('"', '""')
                                pool_conn.execute(
                                    text(f'SET search_path TO "{safe_schema}", public')
                                )

                        if not sql_query or not sql_query.strip():
                            return None

                        result = pool_conn.execute(text(sql_query))
                        return [dict(row) for row in result.mappings().all()]

                data = await asyncio.to_thread(execute_query_sync)

                if data:
                    columns_found = list(data[0].keys())
                    report_generation_logger.info(
                        f"   Query Success | Rows: {len(data)} | Columns: {columns_found}"
                    )
                else:
                    report_generation_logger.warning(
                        f"   Query returned NO DATA for '{current_report_title}'"
                    )
                    yield f"data: {AgentStep(step=step_counter, message=f'Skipped: {current_report_title} (No data).').model_dump_json()}\n\n"
                    continue

                step_counter += 1
                yield f"data: {AgentStep(step=step_counter, message='Saving report data...').model_dump_json()}\n\n"

                cleaned_data = convert_decimals_for_json(data)
                formatted_data = format_dates_in_data(cleaned_data)
                _report_columns = list(data[0].keys()) if data else []
                chart_data_payload = {
                    "type": "table",
                    "data": formatted_data,
                    "title": current_report_title,
                    "column_labels": {c: humanize_column(c) for c in _report_columns},
                }

                new_chart = Chart(
                    user_id=user_id,
                    connection_id=connection_id,
                    prompt=current_definition,
                    chart_type="table",
                    chart_data=json.dumps(chart_data_payload, default=str),
                    title=current_report_title,
                    sql_query=sql_query,
                )
                db.add(new_chart)
                await db.flush()

                new_report = Report(
                    user_id=user_id,
                    name=current_report_name,
                    description=f"Automatically generated: {current_report_title}",
                    is_default=1,
                )
                db.add(new_report)
                await db.flush()

                new_widget = ReportWidget(
                    report_id=new_report.id,
                    chart_id=new_chart.id,
                    widget_type="table",
                    title=current_report_title,
                )
                db.add(new_widget)

                initial_version = ReportVersion(
                    report_id=new_report.id,
                    chart_id=new_chart.id,
                    sql_query=new_chart.sql_query,
                    chart_data=new_chart.chart_data,
                    triggering_prompt="Initial default report generation",
                )
                db.add(initial_version)

                await db.commit()
                generated_reports.append(current_report_title)
                report_generation_logger.info(
                    f"   Successfully Saved Report: {current_report_title}"
                )

            except Exception as report_error:
                report_generation_logger.error(
                    f"   FAILED processing template '{current_report_title}': {report_error}",
                    exc_info=True,
                )
                yield f"data: {AgentStep(step=step_counter, message=f'Skipped report {current_report_title} for now.').model_dump_json()}\n\n"
                await db.rollback()

        final_payload = {"status": "complete", "generated_reports": generated_reports}
        report_generation_logger.info(
            f"--- GENERATION COMPLETE --- | Reports Created: {len(generated_reports)}"
        )
        yield f"data: {AgentStep(step=step_counter + 1, message='Finished.', is_final=True, payload=final_payload).model_dump_json()}\n\n"

    except asyncio.CancelledError:
        _log_stream_cancellation(
            stream_name="default_report_generation_stream",
            current_user=None,
            connection=None,
            session_id=None,
            question=str(connection_id),
        )
        return
    except (
        openai.APIConnectionError,
        openai.RateLimitError,
        openai.APITimeoutError,
        openai.BadRequestError,
        httpx.ConnectError,
        httpx.NetworkError,
        httpx.TimeoutException,
        ConnectionError,
    ) as stream_err:
        user_error = _classify_streaming_error(stream_err)
        log_agent_debug(
            "AGENT STREAM ERROR (mid-stream)",
            {
                "error_type": type(stream_err).__name__,
                "error": str(stream_err),
            },
        )
        final_error_event = _final_assistant_answer_event(
            step=step_counter + 1,
            content=user_error,
        )
        yield f"data: {final_error_event}\n\n"
        return
    except MavenDBAccessRestrictedError:
        yield format_maven_db_restricted_sse_event()
        return
    except Exception as e:
        restricted = resolve_maven_db_restriction(e)
        if restricted is not None:
            yield format_maven_db_restricted_sse_event()
            return
        import traceback

        error_message = _classify_streaming_error(e)
        report_generation_logger.critical(
            f"CRITICAL FAILURE in report generation: {error_message}", exc_info=True
        )
        final_error_event = _final_assistant_answer_event(
            step=step_counter + 1,
            content=error_message,
        )
        yield f"data: {final_error_event}\n\n"
        try:
            await db.rollback()
        except Exception:
            pass


async def run_background_report_generation(connection_id: int, user_id: int):
    """
    Wrapper function for non-streaming background task for reports.
    """
    async with db_manager.SessionLocal() as db:
        try:
            async for _ in generate_all_default_reports_for_user(
                connection_id, user_id, db
            ):
                pass
            report_generation_logger.info(
                f"Background report generation completed for user {user_id} and connection {connection_id}."
            )
        except Exception as e:
            report_generation_logger.error(
                f"Background report generation failed: {e}", exc_info=True
            )
            await db.rollback()


@router.post(
    "/connections/{connection_id}/generate-all-default-reports/stream", tags=["Reports"]
)
async def stream_all_default_reports_generation(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return StreamingResponse(
        generate_all_default_reports_for_user(connection_id, current_user.id, db),
        media_type="text/event-stream",
        headers={
            "X-Accel-Buffering": "no",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )


@router.post(
    "/connections/{connection_id}/trigger-all-default-reports", tags=["Reports"]
)
async def trigger_all_default_reports_generation(
    connection_id: int,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Trigger generation of all default reports for a connection."""
    # Check connection existence
    stmt = select(Connection).where(Connection.id == connection_id)
    result = await db.execute(stmt)
    connection = result.scalar_one_or_none()

    if not connection:
        raise HTTPException(status_code=404, detail="Connection not found")

    permission = await calculate_connection_permission(current_user, connection, db)
    if not permission:
        raise HTTPException(status_code=403, detail="Access denied")

    background_tasks.add_task(
        run_background_report_generation, connection_id, current_user.id
    )

    return {
        "message": "Report generation started in background",
        "connection_id": connection_id,
        "status": "processing",
    }


@router.post("/generate-session-title")
async def generate_session_title(
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """
    Accepts a natural-language query and returns a concise session title (≤ 6 words).
    """
    body = await request.json()
    query = body.get("query", "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="query is required")

    prompt = (
        "Generate a short, clear title (max 6 words) for a chat session "
        f"that starts with this user question: {query!r}\n"
        "Reply with only the title, no quotes, no punctuation at the end."
    )

    response = await get_llm_lite().ainvoke(
        [
            {"role": "system", "content": "You generate concise chat session titles."},
            {"role": "user", "content": prompt},
        ]
    )

    title = response.content.strip() if response and response.content else query[:60]
    return {"title": title}
