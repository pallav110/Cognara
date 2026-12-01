"""Report AI Assistant — direct nlsql graph integration.

Isolated router handling all report AI chat operations, including intent detection and streaming
assistance with interactive clarification/resume flows.
"""

import json
import logging
from datetime import date, datetime
from typing import Any, AsyncGenerator, Dict, List, Optional, Union

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from langgraph.types import Command
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import get_db
from core.dependencies import get_current_user
from core.maven_db_guard import (
    MavenDBAccessRestrictedError,
    format_maven_db_restricted_sse_event,
    resolve_maven_db_restriction,
)
from models import (
    Chart, Connection, Report, ReportChatMessage, ReportVersion,
    ReportWidget, User,
)
from schemas import ReportChatRequest, ReportChatResponse, IntentResponse
from services.agent_connection_utils import ensure_connection_pool_and_langchain_db
from services.cache import redis_manager
from services.llm_provider import get_llm_lite
from utils.report_helpers import convert_decimals_for_json
from utils.file_logging import safe_file_handler
from utils.permissions import calculate_report_permission

from nlsql.checkpointer import ensure_checkpointer_setup
from nlsql.graph import NLSQL_GRAPH_RECURSION_LIMIT, get_graph
from nlsql.streaming import _COMPLETE_EVENTS, _EXPLORER_PASSTHROUGH_EVENTS, _START_EVENTS

from routers.ai_engine import (
    _connection_runtime_view,
    is_remote_query_proxy_connection,
    _prepare_proxy_assistant_langchain_db,
)
from routers.assist_sql_utils import (
    assist_catalog_direct_thinking_message,
    assist_column_context_for_sql,
    execute_assist_sql,
    is_mongo_assist_connection,
    mongo_assist_unavailable_payload,
    repair_assist_sql,
    resolve_assist_company_code,
    resolve_assist_jev_fallback_routing,
    safe_assist_exec_error_message,
    try_assist_catalog_sql,
    user_for_stream_turn,
)

import os
_backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_log_path = os.path.join(_backend_dir, "agent_logs.txt")
_agent_log_handler = safe_file_handler(_log_path)

logger = logging.getLogger("routers.report_ai")
if _agent_log_handler is not None:
    logger.addHandler(_agent_log_handler)
logger.setLevel(logging.DEBUG)

router = APIRouter(tags=["Report AI Assistant"])

class _SafeEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, (datetime, date)):
            return obj.isoformat()
        try:
            return super().default(obj)
        except TypeError:
            return str(obj)

def _sse(event: dict) -> str:
    return f"data: {json.dumps(event, cls=_SafeEncoder)}\n\n"

# ── REPLICATED GREETING CLASSIFICATION CONSTANTS ─────────────────────────────
_GREETING_CLASSIFIER_SYSTEM_PROMPT = """
You are an intent classifier for Ally, an intelligent BI assistant.
Analyze the user's request and classify its primary intent into exactly one of three categories:

1. "conversational" - greetings, small talk, "who are you", "how are you", "hi", "hello", or affirmative/negative responses ("yes", "yes please", "sure", "no", "ok") that just confirm/accept conversational help suggestions.
2. "information"    - the user is asking a question about the data, requesting a summary, asking "what else?" or "explain what you can do" or "what are the clients" (without requesting a database sorting, filtering, or column modification).
3. "modification"   - the user explicitly wants to change/update the report's data or structure, e.g., filtering, sorting, joining, adding or reordering columns.

Use the recent conversation context to resolve short follow-ups like "yes", "yes please", "what else?", "why?", "how?". If the user is responding to conversational suggestions (like "If you want, I can also summarize the report..."), classify them as "information" or "conversational", NOT "modification".

Return minified JSON with a single key:
"intent": one of "conversational", "information", or "modification"

Examples:
"hi there"                    → {"intent":"conversational"}
"hello"                       → {"intent":"conversational"}
"how are you"                 → {"intent":"conversational"}
"yes" (answering "shall I explain?") → {"intent":"conversational"}
"what else?"                  → {"intent":"information"}
"what are the clients"        → {"intent":"information"}
"summarize the sales"         → {"intent":"information"}
"what columns are here?"      → {"intent":"information"}
"Sort this report by revenue" → {"intent":"modification"}
"Filter to only show 2026"    → {"intent":"modification"}
"add client name column"      → {"intent":"modification"}

IMPORTANT: When in doubt, default to "modification".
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

async def _generate_friendly_report_summary(
    action: str,
    chart_type: str,
    title: str,
    row_count: int,
    columns: List[str],
    prompt: str,
) -> str:
    """Generate friendly, dynamic user response via LLM for report updates."""
    try:
        llm = get_llm_lite()
        cols_str = ", ".join(columns[:5]) + ("..." if len(columns) > 5 else "")

        user_msg = f"""Generate a friendly, conversational 1-sentence message for a report assistant user.

Action: {'Updated' if action == 'modified' else 'Created'}
Report Name: {title}
Data: {row_count} rows with columns ({cols_str})
User request: "{prompt}"

Write as if you're Ally, a friendly BI assistant celebrating the report update. Be warm, brief, and mention what the report shows. No markdown."""

        response = await llm.ainvoke([
            {"role": "user", "content": user_msg}
        ])

        summary = (response.content or "").strip()
        return summary if summary else f"Updated report: {title}"
    except Exception as e:
        logger.warning(f"report_summary_gen_error: {e}")
        return f"Updated report: {title}"


async def _generate_report_title_for_modification(
    user_prompt: str,
    old_title: str,
    columns: List[str],
    old_sql: str,
    new_sql: str,
) -> str:
    """Generate updated title reflecting modification context and SQL changes."""
    try:
        llm = get_llm_lite()
        cols_str = ", ".join(columns[:5]) + ("..." if len(columns) > 5 else "")

        user_msg = f"""Given a user's modification request, the old report title, the previous SQL query, and the new SQL query, generate an updated report title.

Old Title: "{old_title}"
User Request: "{user_prompt}"
New Data Columns: {cols_str}
Previous SQL Query:
{old_sql}

New SQL Query:
{new_sql}

Context: User wants to UPDATE the existing report, not create a new one. Compare the SQL queries to identify the precise changes (e.g. changing the top-N limit from 7 to 10, or adding a column).

Generate a concise title (max 8 words) that reflects the modification while keeping the concept recognizable.
Only return the title, no quotes or explanation."""

        response = await llm.ainvoke([
            {"role": "user", "content": user_msg}
        ])

        new_title = (response.content or "").strip().strip('"\'')
        return new_title if new_title and len(new_title) > 0 else old_title
    except Exception as e:
        logger.warning(f"report_title_update_error: {e}")
        return old_title


async def _local_is_conversational_query(prompt: str, conversation_context: str = "") -> tuple[bool, str]:
    """Local, decoupled classification of conversational/informational intents."""
    try:
        # 1. Use the exact same prompt definition as report_intent_classifier to determine if it is a modification
        intent_prompt = f"""
        You are an expert intent classifier for a Business Intelligence (BI) report assistant.
        Analyze the user's request and classify its primary intent.

        You MUST respond with a single, minified JSON object containing one key, "intent", with a value of either "modification" or "information".
        Do not add any explanation or conversational text.

        - "modification": The user wants to change the report's data by filtering, sorting, joining, or reordering columns.
        - "information": The user is asking a question about the data, requesting a summary, or asking for an explanation.

        Now, classify this user request:
        User Request: "{prompt}"
        """
        intent_res = await get_llm_lite().ainvoke(intent_prompt, temperature=0)
        intent_json = json.loads(intent_res.content.strip())
        intent = intent_json.get("intent", "information").lower()

        if intent == "modification":
            return False, ""

        # 2. If it is informational, check if it is conversational greeting/chitchat vs a data question
        greeting_prompt = f"""
        Analyze if the user's message is a simple conversational greeting, small talk, or gratitude (e.g. "hi", "hello", "how are you", "thanks", "thank you").
        Respond with a single JSON object:
        {{"is_greeting": true/false}}
        
        User Message: "{prompt}"
        """
        greet_res = await get_llm_lite().ainvoke(greeting_prompt, temperature=0)
        greet_json = json.loads(greet_res.content.strip())
        is_greeting = greet_json.get("is_greeting", False)

        conv_response = ""
        if is_greeting:
            greeting_resp = await get_llm_lite().ainvoke([
                {"role": "system", "content": _GREETING_RESPONSE_SYSTEM_PROMPT},
                {"role": "user", "content": f"Context:\n{conversation_context or '[none]'}\n\nUser: {prompt}"}
            ], temperature=0.7)
            conv_response = greeting_resp.content.strip()
            return True, conv_response

        # Informational question (Path A bypass)
        return True, ""
    except Exception as e:
        logger.warning(f"local_conversational_classification_failed: {e}")
        return False, ""


# ── ENDPOINTS ────────────────────────────────────────────────────────────────

@router.post("/reports/{report_id}/assist/intent", response_model=IntentResponse)
async def report_ai_intent_classifier(
    report_id: int,
    req_body: ReportChatRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Classifies user request intent into either modification or information."""
    logger.info(f"[report_intent_classifier] start query={req_body.prompt!r} report_id={report_id} user_id={current_user.id}")
    
    # Check Report Access
    stmt = select(Report).where(Report.id == report_id)
    result = await db.execute(stmt)
    report = result.scalar_one_or_none()
    if not report:
        logger.warning(f"[report_intent_classifier] report_not_found: report_id={report_id}")
        raise HTTPException(status_code=404, detail="Report not found.")
    
    # Check permissions
    permission = await calculate_report_permission(current_user, report, db)
    if permission is None:
        logger.warning(f"[report_intent_classifier] access_denied: user_id={current_user.id} report_id={report_id} owner_id={report.user_id}")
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
        logger.info(f"[report_intent_classifier] invoking LLM for classification: query={prompt_text!r}")
        response = await get_llm_lite().ainvoke(classification_prompt)
        response_json = json.loads(response.content.strip())
        intent = response_json.get("intent", "information").lower()
        is_modification = intent == "modification"
        logger.info(f"[report_intent_classifier] classification success: intent={intent} is_modification={is_modification} query={prompt_text!r}")
        return IntentResponse(is_modification=is_modification, prompt=prompt_text)
    except Exception as e:
        logger.error(f"[report_intent_classifier] error: {e}", exc_info=True)
        return IntentResponse(is_modification=False, prompt=prompt_text)


@router.post("/reports/{report_id}/assist/stream", tags=["Report AI Assistant"])
async def report_ai_assistant_stream(
    report_id: int,
    req_body: ReportChatRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    is_retry: bool = Query(False, description="Set to true to activate retry logic."),
):
    logger.info(f"[report_stream] start query={req_body.prompt!r} report_id={report_id} user_id={current_user.id} is_modification={req_body.is_modification} resume_answer={req_body.resume_answer!r}")
    
    # ── 1. PRE-LOAD AND CACHE ORM ATTRIBUTES (GREENLET PROTECTION) ───────────
    result = await db.execute(select(Report).where(Report.id == report_id))
    report = result.scalar_one_or_none()
    if not report:
        logger.warning(f"[report_stream] report_not_found: report_id={report_id}")
        raise HTTPException(status_code=404, detail="Report not found.")
    
    # RBAC/Permission Check
    permission = await calculate_report_permission(current_user, report, db)
    if permission is None:
        logger.warning(f"[report_stream] access_denied: user_id={current_user.id} report_id={report_id} owner_id={report.user_id}")
        raise HTTPException(
            status_code=403,
            detail="Access denied. You do not have permission to view this report.",
        )
    
    report_name_cached = report.name or f"Report {report_id}"
    report_id_cached = report.id
    report_user_id = int(getattr(current_user, "id", 0) or 0)
    report_user_name = (
        str(getattr(current_user, "name", None) or "")
        or str(getattr(current_user, "username", None) or "")
    ).strip()

    widget_result = await db.execute(
        select(ReportWidget).where(ReportWidget.report_id == report_id_cached)
    )
    report_widget = widget_result.scalar_one_or_none()
    if not report_widget or not report_widget.chart_id:
        logger.error(f"[report_stream] widget_or_chart_missing: report_id={report_id_cached}")
        raise HTTPException(status_code=400, detail="Report widget or chart not configured.")
    
    report_widget_id_cached = report_widget.id
    
    report_widget_config_cached = {}
    if report_widget.widget_config:
        try:
            if isinstance(report_widget.widget_config, str):
                report_widget_config_cached = json.loads(report_widget.widget_config)
            else:
                report_widget_config_cached = report_widget.widget_config
        except Exception as e:
            logger.warning(f"[report_stream] Failed to parse widget_config: {e}")
            report_widget_config_cached = {}

    chart_result = await db.execute(
        select(Chart).where(Chart.id == report_widget.chart_id)
    )
    chart = chart_result.scalar_one_or_none()
    if not chart or not chart.connection_id:
        logger.error(f"[report_stream] chart_or_connection_missing: chart_id={report_widget.chart_id}")
        raise HTTPException(status_code=400, detail="Associated chart or database connection not found.")

    chart_id_cached = chart.id
    chart_sql_query_cached = chart.sql_query or ""
    chart_data_cached = chart.chart_data
    chart_type_cached = chart.chart_type
    connection_id_cached = chart.connection_id

    # Resolve Database Connection
    result = await db.execute(
        select(Connection).where(Connection.id == connection_id_cached)
    )
    orm_connection = result.scalar_one_or_none()
    if not orm_connection:
        logger.error(f"[report_stream] connection_missing: connection_id={connection_id_cached}")
        raise HTTPException(status_code=404, detail="Database connection not found.")
    
    connection_runtime = _connection_runtime_view(orm_connection)
    schema_to_use = getattr(connection_runtime, "schema_name", None)
    
    logger.info(f"[report_stream] cached ORM metadata successfully. chart_id={chart_id_cached} connection_id={connection_id_cached} prior_sql_len={len(chart_sql_query_cached)} type={connection_runtime.type}")

    # ── 2. GET CHAT HISTORY ──────────────────────────────────────────────────
    history_result = await db.execute(
        select(ReportChatMessage)
        .where(ReportChatMessage.report_id == report_id_cached)
        .order_by(ReportChatMessage.created_at.asc())
        .limit(10)
    )
    history_models = history_result.scalars().all()

    # Fetch previous report versions to match SQL queries chronologically
    version_result = await db.execute(
        select(ReportVersion)
        .where(ReportVersion.report_id == report_id_cached)
        .order_by(ReportVersion.created_at.asc())
    )
    versions = version_result.scalars().all()

    chat_history_list = []
    version_idx = 0
    for i, msg in enumerate(history_models):
        entry = {"role": msg.message_type, "content": msg.content}
        if msg.message_type == "assistant" and i > 0:
            user_msg = history_models[i - 1]
            if user_msg.message_type == "user" and user_msg.content:
                user_prompt_clean = user_msg.content.strip().lower()
                # Find matching version by walking forward in chronological order
                for v_idx in range(version_idx, len(versions)):
                    v = versions[v_idx]
                    if v.triggering_prompt and v.triggering_prompt.strip().lower() == user_prompt_clean:
                        generated_sql_for_turn = versions[v_idx + 1].sql_query if v_idx + 1 < len(versions) else chart_sql_query_cached
                        entry["_sql"] = generated_sql_for_turn
                        version_idx = v_idx + 1  # advance pointer to avoid double matching
                        break
        chat_history_list.append(entry)

    chat_history_str = "\n".join([f"{m['role']}: {m['content']}" for m in chat_history_list])
    
    logger.info(f"[report_stream] retrieved {len(chat_history_list)} history messages from db with SQL matching")

    # ── 3. DUAL-PATH ROUTING (Conversational / Informational Bypass vs SQL Modification Graph) ──
    is_resume = req_body.resume_answer is not None
    if not is_resume:
        # Determine if this is a modification request
        is_modification = req_body.is_modification
        is_conv = False
        conv_response = ""
        
        if is_modification is None:
            logger.info(f"[report_stream] req_body.is_modification is None. Running _local_is_conversational_query for prompt={req_body.prompt!r}")
            # Classify greeting vs data query
            is_conv, conv_response = await _local_is_conversational_query(req_body.prompt, chat_history_str)
            is_modification = not is_conv
            logger.info(f"[report_stream] local classification completed: is_conv={is_conv} is_modification={is_modification}")

        if not is_modification or is_conv:
            logger.info(f"[report_stream] ROUTED to Path A (Direct QA Bypass) for query={req_body.prompt!r}")
            # PATH A: CONVERSATIONAL & INFORMATIONAL FLOW (Bypasses nlsql Graph)
            async def direct_qa_generator():
                yield _sse({"type": "thinking", "node": "assistant", "message": "Analyzing report..."})
                
                # Build complete context block from cached attributes
                parsed_data = {}
                try:
                    parsed_data = json.loads(chart_data_cached or "{}")
                except Exception:
                    pass
                data_rows = parsed_data.get("data", [])
                columns = list(data_rows[0].keys()) if data_rows else []
                total_row_count = len(data_rows)
                total_column_count = len(columns)

                context_block = {
                    "report_name": report_name_cached,
                    "current_sql": chart_sql_query_cached,
                    "columns": columns,
                    "total_rows": total_row_count,
                    "total_columns": total_column_count,
                    "data_sample": data_rows[:20],  # Pass up to 20 rows of sample data for context
                }

                # Construct prompts based on intent
                if is_conv and conv_response:
                    logger.info(f"[report_stream] Path A - executing greeting flow. response={conv_response!r}")
                    # Simple greeting/conversational flow
                    yield _sse({"type": "node_complete", "node": "assistant"})
                    complete_content = conv_response
                    # Stream the response chunk-by-chunk for UX consistency
                    for chunk in [conv_response[i:i+4] for i in range(0, len(conv_response), 4)]:
                        yield _sse({"type": "reasoning", "content": chunk})
                        await asyncio.sleep(0.02)
                else:
                    # Informational question about report structure or data
                    system_prompt = (
                        "You are Ally, a friendly and intelligent BI assistant. The user is asking an informational "
                        "or context-based question about their report. Answer the question completely, accurately, and "
                        "concisely using the provided report context (SQL query, columns, metadata, and data sample rows).\n"
                        "CRITICAL: Always assume the data provided in the context is the complete report data. Do NOT use words like 'sample', 'preview', 'subset', or mention that the context has limited rows. Answer the question as if you are looking at the complete dataset directly, referring to it as 'the report data' or 'the data'.\n"
                        "For questions about row counts or column counts, always reference the 'total_rows' and 'total_columns' values provided in the context metadata. These reflect the actual complete dataset counts.\n"
                        "Do NOT mention writing new SQL queries or editing database structure unless specifically asked."
                    )
                    user_prompt = f"Report Context:\n{json.dumps(context_block, indent=2)}\n\nChat History:\n{chat_history_str}\n\nUser Question: {req_body.prompt}"
                    
                    logger.info(f"[report_stream] Path A - executing informational direct Q&A LLM stream. prompt={req_body.prompt!r}")
                    yield _sse({"type": "node_complete", "node": "assistant"})
                    
                    complete_content = ""
                    try:
                        async for chunk in get_llm_lite().astream([
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt}
                        ]):
                            token = chunk.content
                            if token:
                                complete_content += token
                                yield _sse({"type": "reasoning", "content": token})
                        logger.info(f"[report_stream] Path A - LLM stream complete. Generated content length: {len(complete_content)}")
                    except Exception as llm_err:
                        logger.error(f"[report_stream] direct_qa_llm_stream_failed: {llm_err}")
                        complete_content = "I was unable to retrieve the answer for you. Please try again."
                        yield _sse({"type": "reasoning", "content": complete_content})

                # Save history
                try:
                    logger.info(f"[report_stream] saving Path A conversation messages to history: query={req_body.prompt!r}")
                    db.add(ReportChatMessage(
                        report_id=report_id_cached,
                        message_type="user",
                        content=req_body.prompt
                    ))
                    db.add(ReportChatMessage(
                        report_id=report_id_cached,
                        message_type="assistant",
                        content=complete_content
                    ))
                    await db.commit()
                    logger.info("[report_stream] Path A history saved successfully")
                except Exception as db_err:
                    logger.warning(f"[report_stream] direct_qa_history_save_failed: {db_err}")
                    await db.rollback()

                final_payload = ReportChatResponse(
                    response_type="answer",
                    content=complete_content
                ).model_dump(mode="json")
                yield _sse({"type": "final", "is_final": True, "payload": final_payload})

            import asyncio
            return StreamingResponse(direct_qa_generator(), media_type="text/event-stream")

    # ── 4. STREAM GENERATOR FLOW ─────────────────────────────────────────────
    async def event_generator() -> AsyncGenerator[str, None]:
        nonlocal chart_sql_query_cached

        stream_user = await user_for_stream_turn(db, report_user_id)

        async def _bound_stream_user() -> User:
            return await user_for_stream_turn(db, report_user_id)

        company_code = resolve_assist_company_code(stream_user, connection_runtime)
        user_tz_hdr = request.headers.get("X-User-Timezone", "UTC")
        user_localtime_hdr = request.headers.get("X-User-Localtime", "")

        redis_key = f"report_session:{report_user_id}:{report_id_cached}"
        # Clean prior_sql from ANSI escape codes and terminal color codes
        prior_sql = chart_sql_query_cached
        if prior_sql:
            import re
            ansi_escape = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')
            prior_sql = ansi_escape.sub('', prior_sql)
            prior_sql = re.sub(r'\[\d+m', '', prior_sql)
            
        db_dialect = "mysql"
        is_proxy = is_remote_query_proxy_connection(connection_runtime)
        
        logger.info(f"[report_stream] ROUTED to Path B (SQL Modification Graph) for query={req_body.prompt!r}")
        try:
            # Setup LangChain DB Connection wrapper
            if is_proxy:
                logger.info("[report_stream] Path B - establishing proxy connection")
                langchain_db, _ = await _prepare_proxy_assistant_langchain_db(
                    db=db,
                    current_user=stream_user,
                    connection=connection_runtime,
                    workflow_name="report_ai_assistant",
                )
            else:
                logger.info("[report_stream] Path B - establishing direct connection")
                langchain_db, pool_err = await ensure_connection_pool_and_langchain_db(
                    connection_runtime,
                    schema_to_use=schema_to_use if connection_runtime.type.lower() == "postgresql" else None,
                )
                if pool_err:
                    logger.error(f"[report_stream] Path B - Database pool failure: {pool_err}")
                    yield _sse({"type": "error", "message": f"Database pool failure: {pool_err}"})
                    return

            if langchain_db:
                raw_dialect = (getattr(langchain_db, "dialect", "mysql") or "mysql").lower().strip()
                dialect_mapping = {
                    "postgresql": "postgres",
                    "postgres": "postgres",
                    "mysql": "mysql",
                    "sqlite": "sqlite",
                    "oracle": "oracle",
                    "mssql": "tsql",
                }
                db_dialect = dialect_mapping.get(raw_dialect, raw_dialect)
                from nlsql.agent_core.tools import register_langchain_db
                register_langchain_db(int(connection_id_cached), langchain_db)
            logger.info(f"[report_stream] Path B - Connection established. Dialect: {db_dialect}")

            available_tables: list[str] = []
            try:
                if langchain_db and hasattr(langchain_db, "get_table_names"):
                    available_tables = langchain_db.get_table_names() or []
                logger.info(
                    "[report_stream] Path B - Pre-loaded %d available tables",
                    len(available_tables),
                )
            except Exception as schema_err:
                logger.warning(f"[report_stream] failed_to_resolve_full_schema: {schema_err}")

            # Check if this is a resume
            if is_resume:
                # Support "skip" to clear the session and exit the loop
                if req_body.resume_answer and str(req_body.resume_answer).strip().lower() == "skip":
                    logger.info(f"[report_stream] Path B (RESUME) - Skip keyword detected. Clearing session: key={redis_key}")
                    if redis_manager.redis_client:
                        await redis_manager.redis_client.delete(redis_key)
                    yield _sse({
                        "type": "answer",
                        "content": "Skipped. I've cancelled the pending clarification query. What would you like to do next?"
                    })
                    return

                # Restore variables from Redis
                cached = await redis_manager.redis_client.get(redis_key) if redis_manager.redis_client else None
                pending_context = json.loads(cached) if cached else {}
                prior_sql = pending_context.get("prior_sql") or chart_sql_query_cached
                if prior_sql:
                    import re
                    ansi_escape = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')
                    prior_sql = ansi_escape.sub('', prior_sql)
                    prior_sql = re.sub(r'\[\d+m', '', prior_sql)
                logger.info(f"[report_stream] Path B (RESUME) - Restored state from Redis key={redis_key} | prior_sql_len={len(prior_sql)} | resume_answer={req_body.resume_answer!r}")
                graph_input = Command(resume=req_body.resume_answer)
            else:
                # Extract tables from prior_sql to seed grounding hints
                prior_tables = []
                if prior_sql:
                    try:
                        import sqlglot
                        from sqlglot import exp
                        ast = sqlglot.parse_one(prior_sql)
                        prior_tables = list({t.name for t in ast.find_all(exp.Table)})
                        logger.info(f"[report_stream] Extracted tables from prior_sql: {prior_tables}")
                    except Exception as parse_err:
                        logger.warning(f"[report_stream] failed to parse prior_sql with sqlglot: {parse_err}")
                        import re
                        pattern = r'(?:FROM|JOIN)\s+[`"\'\[]?([a-zA-Z0-9_]+)[`"\'\]]?(?:\.[`"\'\[]?([a-zA-Z0-9_]+)[`"\'\]]?)?'
                        raw_matches = []
                        for match in re.finditer(pattern, prior_sql, re.IGNORECASE):
                            schema_part, table_part = match.groups()
                            tbl = table_part if table_part else schema_part
                            if tbl:
                                raw_matches.append(tbl)
                        prior_tables = list(set(raw_matches))
                        logger.info(f"[report_stream] Regex extracted tables from prior_sql: {prior_tables}")

                # Configure initial State (routing flags set after Jev fallback resolution)
                graph_input = {
                    "query": req_body.prompt,
                    "connection_id": str(connection_id_cached),
                    "company_code": company_code,
                    "user_id": str(report_user_id),
                    "user_name": report_user_name,
                    "user_tz": user_tz_hdr,
                    "user_localtime": user_localtime_hdr,
                    "db_session_id": report_id_cached,
                    "prior_sql": prior_sql,
                    "chat_history": chat_history_list,
                    "bypass_interrupts": False,
                    "sql_only": True,
                    "is_report_modification": False,
                    "is_dashboard_assist": False,
                    "follow_up_type": "new",
                    "column_context": {},
                    "hints": {"table_hints": prior_tables},
                    "structured_intent": {},
                    "generated_sql": "",
                    "validation_passed": False,
                    "validation_errors": [],
                    "replan_count": 0,
                    "sql_retry_count": 0,
                    "reflection_count": 0,
                    "planner_clarification_count": 0,
                    "early_sql": None,
                    "feedback_decision": None,
                }

            jev_routing: dict[str, Any] = {}
            if not is_resume and isinstance(graph_input, dict):
                effective_table_list = list(available_tables or [])
                jev_routing = await resolve_assist_jev_fallback_routing(
                    db=db,
                    connection=connection_runtime,
                    company_code=company_code,
                    query=req_body.prompt,
                    effective_tables=effective_table_list,
                    available_tables=effective_table_list,
                    log_prefix="REPORT_AI",
                )
                graph_input.update(
                    {
                        **(jev_routing.get("fallback_defaults") or {}),
                        **(jev_routing.get("catalog_pins") or {}),
                        "direct_simple_nlsql_fallback": bool(
                            jev_routing.get("direct_simple_nlsql_fallback")
                        ),
                        "direct_fallback_reason": str(
                            jev_routing.get("direct_fallback_reason") or ""
                        ),
                        "answer_authority": str(
                            jev_routing.get("answer_authority") or "approved"
                        ),
                    }
                )
                if (
                    graph_input.get("direct_simple_nlsql_fallback")
                    and graph_input.get("direct_fallback_reason") == "kb_unpublished"
                ):
                    graph_input.update(
                        {
                            "kb_embedding_unavailable": True,
                            "grounding_failure": {
                                "code": "SCHEMA_CATALOG_UNAVAILABLE",
                                "retryable": False,
                                "message": (
                                    "Knowledge base is not published for this connection; "
                                    "using provisional Jev schema fallback."
                                ),
                            },
                            "final_response": "",
                            "schema_explorer_blocked": False,
                            "schema_explorer_blocked_message": "",
                        }
                    )
                use_jev_front_door = bool(
                    graph_input.get("direct_simple_nlsql_fallback")
                )
                if use_jev_front_door:
                    graph_input["is_report_modification"] = False
                    graph_input["is_dashboard_assist"] = True
                    graph_input["follow_up_type"] = "new"
                    graph_input["final_response"] = ""
                    logger.info(
                        "[report_stream] ROUTE=jev_luna_direct "
                        "(phase1_breakdown → fallback_prepare → Jev-Luna)"
                    )
                elif (prior_sql or "").strip():
                    graph_input["is_report_modification"] = True
                    graph_input["is_dashboard_assist"] = False
                    graph_input["follow_up_type"] = "refine"
                    logger.info(
                        "[report_stream] ROUTE=sql_modifier "
                        "(is_report_modification=True, prior_sql_len=%d)",
                        len(prior_sql or ""),
                    )
                else:
                    graph_input["is_report_modification"] = False
                    graph_input["is_dashboard_assist"] = True
                    graph_input["follow_up_type"] = "new"
                    logger.info(
                        "[report_stream] ROUTE=creation_path "
                        "(is_dashboard_assist=True, no prior_sql)"
                    )

                logger.info(
                    "[report_stream] Path B (NEW) - graph state prior_sql_len=%d "
                    "direct_jev_fallback=%s is_report_modification=%s "
                    "is_dashboard_assist=%s",
                    len(prior_sql or ""),
                    graph_input.get("direct_simple_nlsql_fallback"),
                    graph_input.get("is_report_modification"),
                    graph_input.get("is_dashboard_assist"),
                )

            modifier_column_context: dict[str, list[str]] = {}
            if (prior_sql or "").strip():
                modifier_column_context = await assist_column_context_for_sql(
                    db=db,
                    connection=connection_runtime,
                    company_code=company_code,
                    sql=prior_sql,
                    effective_tables=available_tables,
                    log_prefix="REPORT_AI",
                )
                if not is_resume and graph_input and isinstance(graph_input, dict):
                    graph_input["column_context"] = modifier_column_context

            catalog_path_values: Optional[dict[str, Any]] = None
            catalog_pre_rows: Optional[list[dict[str, Any]]] = None
            mongo_assist_connection = is_mongo_assist_connection(connection_runtime)
            if (
                not is_resume
                and not is_proxy
                and (
                    mongo_assist_connection
                    or not jev_routing.get("direct_simple_nlsql_fallback")
                )
            ):
                try:
                    catalog_path_values = await try_assist_catalog_sql(
                        surface="report",
                        db=db,
                        connection=connection_runtime,
                        company_code=company_code,
                        query=req_body.prompt,
                        prior_sql=prior_sql,
                        effective_tables=available_tables,
                        chat_history=chat_history_list,
                        user_name=report_user_name,
                        user_tz=user_tz_hdr,
                        user_localtime=user_localtime_hdr,
                    )
                    if catalog_path_values and (prior_sql or "").strip():
                        cat_rows_first = list(catalog_path_values.get("query_result") or [])
                        cat_sql_first = (catalog_path_values.get("generated_sql") or "").strip()
                        if cat_sql_first and not cat_rows_first:
                            catalog_path_values = await try_assist_catalog_sql(
                                surface="report",
                                db=db,
                                connection=connection_runtime,
                                company_code=company_code,
                                query=(
                                    f"{req_body.prompt.strip()}\n\n"
                                    "Update the prior report SQL. Prior result had data; "
                                    "avoid filters that return zero rows unless the user asked.\n"
                                    f"Prior SQL:\n{prior_sql.strip()}"
                                ),
                                prior_sql=prior_sql,
                                effective_tables=available_tables,
                                chat_history=chat_history_list,
                                user_name=report_user_name,
                                user_tz=user_tz_hdr,
                                user_localtime=user_localtime_hdr,
                            )
                except Exception as catalog_err:
                    logger.warning(
                        "[report_stream] catalog-direct failed%s: %s",
                        " (mongo — no SQL graph fallback)" if mongo_assist_connection else ", falling back to graph",
                        catalog_err,
                        exc_info=True,
                    )
                    if mongo_assist_connection:
                        catalog_path_values = mongo_assist_unavailable_payload(
                            "Mongo analytics could not complete. Please retry after connection sync.",
                            reason="mongo_assist_exception",
                        )
                    else:
                        catalog_path_values = None
                if (
                    catalog_path_values is not None
                    and mongo_assist_connection
                ):
                    cat_sql_m = (catalog_path_values.get("generated_sql") or "").strip()
                    cat_rows_m = list(catalog_path_values.get("query_result") or [])
                    if cat_sql_m and not cat_rows_m:
                        logger.info(
                            "[report_stream] mongo assist returned 0 rows — keeping pipeline (no SQL graph)",
                        )

            await ensure_checkpointer_setup()
            graph = get_graph()
            thread_id = f"report_{report_id_cached}_{report_user_id}"
            config = {
                "recursion_limit": NLSQL_GRAPH_RECURSION_LIMIT,
                "configurable": {
                    "thread_id": thread_id,
                    "db": db,
                    "is_admin": stream_user.is_admin(),
                    "connection": connection_runtime,
                    "user": stream_user,
                    "catalog_readiness": jev_routing.get("catalog_readiness"),
                    "catalog_snapshot": jev_routing.get("catalog_snapshot"),
                },
            }

            final_state: dict[str, Any] = {}
            if catalog_path_values is not None:
                yield _sse({
                    "type": "thinking",
                    "node": "catalog_direct",
                    "message": assist_catalog_direct_thinking_message(
                        catalog_path_values,
                        surface="report",
                    ),
                })
                yield _sse({"type": "node_complete", "node": "catalog_direct"})
                final_state = dict(catalog_path_values)
                catalog_pre_rows = list(catalog_path_values.get("query_result") or [])
            elif mongo_assist_connection and not is_resume:
                logger.warning(
                    "[report_stream] mongo connection with no assist result — skipping SQL LangGraph",
                )
                yield _sse({
                    "type": "error",
                    "message": (
                        "MongoDB report analytics use mongo_kb or mongo_jev assist only. "
                        "Could not produce a pipeline for this request."
                    ),
                })
                return
            else:
                logger.info(f"[report_stream] Path B - Starting graph stream for thread_id={thread_id}")
                event_count = 0
                async for event in graph.astream_events(graph_input, config=config, version="v2"):
                    if await request.is_disconnected():
                        logger.info("[report_stream] Path B - Stream cancelled by disconnected client.")
                        return

                    event_count += 1
                    etype = event.get("event", "")
                    name = event.get("name", "")
                    data = event.get("data") or {}

                    if etype == "on_custom_event":
                        payload = data if isinstance(data, dict) else {}

                        if name in _START_EVENTS:
                            node = name.replace("_start", "").replace("_started", "")
                            yield _sse({
                                "type": "thinking",
                                "node": node,
                                "message": payload.get("message", f"{node}..."),
                            })

                        elif name == "reasoning_token":
                            yield _sse({
                                "type": "reasoning_token",
                                "node": payload.get("node", ""),
                                "content": payload.get("content", ""),
                            })

                        elif name in _COMPLETE_EVENTS:
                            node = name.replace("_complete", "").replace("_decision", "")
                            yield _sse({"type": "node_complete", "node": node})

                        elif name in _EXPLORER_PASSTHROUGH_EVENTS:
                            yield _sse({"type": name, **payload})

                        elif "clarification" in name or "interrupt" in name:
                            yield _sse({
                                "type": "clarification_request",
                                "question": payload.get("question", "Could you clarify your question?"),
                                "source": payload.get("source", ""),
                                "report_id": report_id_cached,
                                **{k: v for k, v in payload.items() if k not in ("question", "source")},
                            })

                logger.info(f"[report_stream] Path B - Graph stream finished. Event count: {event_count}")
                snapshot = graph.get_state(config)
                interrupt_payload = None
                for task in (getattr(snapshot, "tasks", None) or []):
                    for intr in (getattr(task, "interrupts", None) or []):
                        interrupt_payload = getattr(intr, "value", None) or intr
                        break
                    if interrupt_payload:
                        break

                if interrupt_payload:
                    context_data = {
                        "prior_sql": prior_sql,
                        "connection_id": connection_id_cached,
                    }
                    logger.info(
                        "[report_stream] Path B - INTERRUPT hit. Saving state context to Redis key=%s",
                        redis_key,
                    )
                    if redis_manager.redis_client:
                        await redis_manager.redis_client.setex(
                            redis_key, 86400, json.dumps(context_data),
                        )

                    p = interrupt_payload if isinstance(interrupt_payload, dict) else {"raw": str(interrupt_payload)}
                    yield _sse({
                        "type": "interrupt_request",
                        "question": p.get("question", "Could you clarify?"),
                        "interrupt_type": p.get("type", "clarification"),
                        "source": p.get("source", ""),
                        "report_id": report_id_cached,
                        "payload": {**p, "report_id": report_id_cached},
                    })
                    return

                final_state = dict(getattr(snapshot, "values", {}) or {})

            generated_sql = (final_state.get("generated_sql") or "").strip()
            final_response = (final_state.get("final_response") or "").strip()
            sql_explanation = final_state.get("sql_explanation") or "I've processed your query."
            follow_up = final_state.get("follow_up_type") or "refine"

            if not generated_sql and final_response:
                yield _sse({
                    "type": "error",
                    "message": final_response,
                })
                return

            logger.info(
                "[report_stream] Path B - SQL ready follow_up=%s generated_sql_len=%d",
                follow_up,
                len(generated_sql),
            )

            connection_type = str(getattr(connection_runtime, "type", "") or "").lower()
            workflow_user = await _bound_stream_user()
            mongo_collection_hint = str(final_state.get("mongo_collection") or "").strip()

            # Execute & Save modifications
            if follow_up in ("new", "extend", "refine") and generated_sql:
                data: list[dict[str, Any]] = []
                try:
                    if catalog_pre_rows:
                        data = list(catalog_pre_rows)
                    if not data:
                        try:
                            data, generated_sql = await execute_assist_sql(
                                db=db,
                                workflow_user=workflow_user,
                                connection=connection_runtime,
                                schema_to_use=schema_to_use,
                                generated_sql=generated_sql,
                                connection_type=connection_type,
                                workflow_name="report_ai_assistant.modify_report_sql",
                                mongo_collection=mongo_collection_hint or None,
                            )
                        except Exception as graph_exec_err:
                            exec_recovered = False
                            err_text = str(graph_exec_err)
                            if (prior_sql or "").strip() and "unknown column" in err_text.lower():
                                repaired_sql = await repair_assist_sql(
                                    failed_sql=generated_sql,
                                    prior_sql=prior_sql,
                                    user_query=req_body.prompt,
                                    column_context=modifier_column_context,
                                    connection_type=connection_type,
                                    exec_error=err_text,
                                )
                                if repaired_sql:
                                    try:
                                        data, generated_sql = await execute_assist_sql(
                                            db=db,
                                            workflow_user=workflow_user,
                                            connection=connection_runtime,
                                            schema_to_use=schema_to_use,
                                            generated_sql=repaired_sql,
                                            connection_type=connection_type,
                                            workflow_name="report_ai_assistant.modify_report_sql",
                                            mongo_collection=mongo_collection_hint or None,
                                        )
                                        exec_recovered = True
                                    except Exception as repair_exc:
                                        graph_exec_err = repair_exc
                                        err_text = str(repair_exc)

                            if not exec_recovered and (prior_sql or "").strip():
                                recovery = await try_assist_catalog_sql(
                                    surface="report",
                                    db=db,
                                    connection=connection_runtime,
                                    company_code=company_code,
                                    query=(
                                        f"{req_body.prompt.strip()}\n\n"
                                        f"Apply this change to the existing report SQL.\n"
                                        f"Prior SQL:\n{prior_sql.strip()}"
                                    ),
                                    prior_sql=prior_sql,
                                    effective_tables=available_tables,
                                    chat_history=chat_history_list,
                                    user_name=report_user_name,
                                    user_tz=user_tz_hdr,
                                    user_localtime=user_localtime_hdr,
                                )
                                if recovery and (recovery.get("generated_sql") or "").strip():
                                    rec_sql = (recovery.get("generated_sql") or "").strip()
                                    rec_rows = list(recovery.get("query_result") or [])
                                    if rec_rows:
                                        data = rec_rows
                                        generated_sql = rec_sql
                                    else:
                                        rec_mongo_col = str(
                                            recovery.get("mongo_collection") or mongo_collection_hint or ""
                                        ).strip()
                                        data, generated_sql = await execute_assist_sql(
                                            db=db,
                                            workflow_user=workflow_user,
                                            connection=connection_runtime,
                                            schema_to_use=schema_to_use,
                                            generated_sql=rec_sql,
                                            connection_type=connection_type,
                                            workflow_name="report_ai_assistant.modify_report_sql",
                                            mongo_collection=rec_mongo_col or None,
                                        )
                                    exec_recovered = True
                                elif not exec_recovered:
                                    raise graph_exec_err
                            elif not exec_recovered:
                                raise graph_exec_err
                    logger.info(
                        "[report_stream] Path B - SQL execution completed. Returned %d rows",
                        len(data),
                    )
                except Exception as sql_exec_err:
                    logger.error(
                        "[report_stream] Path B - SQL execution failed: %s",
                        sql_exec_err,
                        exc_info=True,
                    )
                    yield _sse({
                        "type": "error",
                        "message": safe_assist_exec_error_message(sql_exec_err),
                    })
                    return

                cleaned_data = convert_decimals_for_json(data)
                
                # Fetch chart to update
                c_stmt = select(Chart).where(Chart.id == chart_id_cached)
                c_res = await db.execute(c_stmt)
                chart_to_update = c_res.scalar_one_or_none()
                if not chart_to_update:
                    logger.error(f"[report_stream] Path B - Associated chart not found: chart_id={chart_id_cached}")
                    yield _sse({"type": "error", "message": "Associated chart not found."})
                    return

                # Create Report Version snapshot (for undo functionality)
                logger.info(f"[report_stream] Path B - Creating ReportVersion snapshot in database for report_id={report_id_cached}")
                db.add(ReportVersion(
                    report_id=report_id_cached,
                    chart_id=chart_id_cached,
                    sql_query=chart_to_update.sql_query,
                    chart_data=chart_to_update.chart_data,
                    widget_config_snapshot=json.dumps(report_widget_config_cached),
                    triggering_prompt=req_body.prompt,
                ))

                # Save new SQL & data, and update title
                logger.info(f"[report_stream] Path B - Committing new SQL query & chart data to database for chart_id={chart_id_cached}")
                old_sql_cached = chart_to_update.sql_query
                chart_to_update.sql_query = generated_sql
                parsed_data = json.loads(chart_to_update.chart_data or "{}")
                parsed_data["data"] = cleaned_data
                if cleaned_data:
                    columns = list(cleaned_data[0].keys())
                    from services.chart_suggestions import humanize_column
                    parsed_data["column_labels"] = {c: humanize_column(c) for c in columns}
                chart_to_update.chart_data = json.dumps(parsed_data, cls=_SafeEncoder)

                # Fetch report and widget to update title
                r_stmt = select(Report).where(Report.id == report_id_cached)
                r_res = await db.execute(r_stmt)
                report_to_update = r_res.scalar_one_or_none()

                w_stmt = select(ReportWidget).where(ReportWidget.report_id == report_id_cached, ReportWidget.chart_id == chart_id_cached)
                w_res = await db.execute(w_stmt)
                widget_to_update = w_res.scalar_one_or_none()

                columns_list = list(cleaned_data[0].keys()) if cleaned_data else []
                new_title = await _generate_report_title_for_modification(
                    user_prompt=req_body.prompt,
                    old_title=report_name_cached,
                    columns=columns_list,
                    old_sql=old_sql_cached,
                    new_sql=generated_sql,
                )

                if report_to_update:
                    report_to_update.name = new_title
                if widget_to_update:
                    widget_to_update.title = new_title
                chart_to_update.title = new_title

                await db.commit()
                logger.info("[report_stream] Path B - SQL, data, title, and widget title updates committed successfully")

                # Build final response payload and generate friendly summary
                summary = await _generate_friendly_report_summary(
                    action="modified",
                    chart_type=chart_type_cached or "report",
                    title=new_title,
                    row_count=len(cleaned_data),
                    columns=columns_list,
                    prompt=req_body.prompt,
                )

                final_payload = ReportChatResponse(
                    response_type="chart_update",
                    content=summary,
                    updated_chart_data=parsed_data,
                    sql_query=generated_sql,
                    updated_widget_config=report_widget_config_cached,
                ).model_dump(mode="json")
            else:
                logger.info("[report_stream] Path B - No modifications detected. Treating as conversational response")
                summary = sql_explanation
                # Conversational response
                final_payload = ReportChatResponse(
                    response_type="answer",
                    content=sql_explanation
                ).model_dump(mode="json")

            # Save Message to History
            logger.info(f"[report_stream] Path B - Saving chat message log to DB history for report_id={report_id_cached}")
            db.add(ReportChatMessage(
                report_id=report_id_cached,
                message_type="user",
                content=req_body.prompt
            ))
            db.add(ReportChatMessage(
                report_id=report_id_cached,
                message_type="assistant",
                content=summary
            ))
            await db.commit()
            logger.info("[report_stream] Path B - Conversation history updated successfully")

            # Clear Redis context state upon successful execution completion
            logger.info(f"[report_stream] Path B - Deleting Redis session context key={redis_key}")
            if redis_manager.redis_client:
                await redis_manager.redis_client.delete(redis_key)

            # Emit final completed event
            logger.info(f"[report_stream] Path B - Yielding final payload event to client")
            yield _sse({"type": "final", "is_final": True, "payload": final_payload})

        except MavenDBAccessRestrictedError:
            yield format_maven_db_restricted_sse_event()
        except Exception as e:
            restricted = resolve_maven_db_restriction(e)
            if restricted is not None:
                yield format_maven_db_restricted_sse_event()
                return
            logger.error(f"[report_stream] Path B - Exception occurred: {e}", exc_info=True)
            yield _sse({"type": "error", "message": "An error occurred while processing the request."})
            await db.rollback()

    return StreamingResponse(event_generator(), media_type="text/event-stream")
