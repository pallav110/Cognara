"""Dashboard AI Assistant — direct nlsql graph integration.

Replaces the old LangChain Agent wrapper in ai_engine.py with a direct
nlsql graph invocation. Graph runs phase1_breakdown → mini_explainer
→ supervisor → validator, then the endpoint executes SQL and creates widgets.

New query:      phase1_breakdown → mini_explainer → supervisor → validator → END
Modification:   sql_modifier → (cosmetic:validator | structural:supervisor→validator) → END
Post-graph:     read generated_sql → execute SQL → chart suggestion → create widget
"""

import json
import logging
import time
from datetime import date, datetime
from typing import Any, AsyncGenerator, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from langgraph.types import Command
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from config.database import get_db
from core.dependencies import get_current_user
from core.maven_db_guard import (
    MavenDBAccessRestrictedError,
    format_maven_db_restricted_sse_event,
    resolve_maven_db_restriction,
)
from models import (
    Chart, Connection, Dashboard, DashboardChatMessage, DashboardChatSession,
    DashboardWidget, User,
)
from schemas import AgentStep, DashboardChatRequest, DashboardChatResponse
from services.agent_connection_utils import ensure_connection_pool_and_langchain_db
from services.cache import redis_manager
from services.chart_suggestions import (
    beautify_scalar_chart_rows,
    finish_metric_chart_payload,
    generate_chart_title,
    get_chart_suggestion,
    get_fallback_chart_suggestion,
    humanize_column,
    normalize_sql_expression_columns,
)
from services.feedback_rules import get_relevant_rules
from services.llm_provider import get_llm, get_llm_lite
from services.schema_cache import get_cached_table_names
from services.sql_guardrails import find_blocked_tables_in_sql
from utils.permissions import calculate_connection_permission, calculate_effective_permission
from utils.report_helpers import convert_decimals_for_json
from utils.widget_placement import suggest_widget_placement

from nlsql.checkpointer import ensure_checkpointer_setup
from nlsql.graph import NLSQL_GRAPH_RECURSION_LIMIT, get_graph
from nlsql.streaming import _COMPLETE_EVENTS, _EXPLORER_PASSTHROUGH_EVENTS, _START_EVENTS

from routers.ai_engine import (
    _connection_runtime_view,
    _deprecated_tables_block_message,
    _execute_sql_for_ai_workflow,
    _get_combined_prompt_context_block,
    _prepare_proxy_assistant_langchain_db,
    _resolve_deprecated_tables_from_company_context,
    _resolve_effective_table_names_with_timeout,
    _sanitize_table_names_for_sql_db,
    _sanitize_sql_quoting,
    _apply_postgres_casts,
    _safe_exception_message,
    generate_filters_for_chart,
    is_conversational_query,
    is_remote_query_proxy_connection,
    log_agent_debug,
    log_error,
    TresProxyError,
    dashboard_ai_intent_classifier,
)
from routers.dashboards import convert_dashboard_to_response, create_dashboard_log
from routers.alerts import create_alerts
from routers.assist_sql_utils import (
    assist_catalog_direct_thinking_message as _assist_catalog_thinking_message,
    assist_column_context_for_sql as _dashboard_column_context_for_sql,
    execute_assist_sql as _dashboard_execute_widget_sql,
    is_mongo_assist_connection as _is_mongo_assist_connection,
    is_mongo_assist_payload as _is_mongo_assist_payload,
    mongo_assist_unavailable_payload as _mongo_assist_unavailable_payload,
    prepare_assist_sql_for_exec as _dashboard_prepare_sql_for_exec,
    repair_assist_sql as _dashboard_repair_widget_sql,
    is_assist_schema_snapshot_blocked,
    resolve_assist_company_code,
    resolve_assist_jev_fallback_routing,
    safe_assist_exec_error_message as _dashboard_safe_exec_error_message,
    try_assist_catalog_sql,
    user_for_stream_turn as _user_for_stream_turn,
)
from schemas import AlertCreate

logger = logging.getLogger(__name__)
router = APIRouter(tags=["Dashboard AI Assistant"])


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


async def _dashboard_try_catalog_sql(
    *,
    db: AsyncSession,
    connection: Any,
    company_code: str,
    query: str,
    prior_sql: str,
    effective_tables: list[str],
    chat_history: list[dict[str, Any]] | None,
    user_name: str,
    user_tz: str | None,
    user_localtime: str | None,
) -> Optional[dict[str, Any]]:
    return await try_assist_catalog_sql(
        surface="dashboard",
        db=db,
        connection=connection,
        company_code=company_code,
        query=query,
        prior_sql=prior_sql,
        effective_tables=effective_tables,
        chat_history=chat_history,
        user_name=user_name,
        user_tz=user_tz,
        user_localtime=user_localtime,
    )


def _prior_sql_from_widget_context(
    widget_id: int,
    widget_context_list: list[dict[str, Any]],
) -> str:
    for entry in widget_context_list or []:
        if int(entry.get("widget_id") or 0) != int(widget_id):
            continue
        raw = str(entry.get("sql_query") or "").strip()
        if raw and raw.lower() != "no sql query available.":
            return raw
    return ""


def _dashboard_modify_keywords(prompt_lower: str) -> bool:
    modify_words = (
        "update", "change", "modify", "edit", "same", "make it",
        "instead of", "rather than", "switch to", "replace", "convert",
    )
    return any(w in prompt_lower for w in modify_words)


async def _prior_chart_layout_from_widget(
    db: AsyncSession,
    widget_id: int,
) -> tuple[list[str], dict[str, Any]]:
    """Columns + parsed chart_data payload from an existing widget (for zero-row modifies)."""
    result = await db.execute(
        select(DashboardWidget)
        .options(selectinload(DashboardWidget.chart))
        .where(DashboardWidget.id == widget_id)
    )
    widget = result.scalar_one_or_none()
    if not widget or not widget.chart or not widget.chart.chart_data:
        return [], {}
    try:
        payload = json.loads(widget.chart.chart_data)
        if not isinstance(payload, dict):
            return [], {}
        rows = payload.get("data") or []
        columns = list(rows[0].keys()) if rows else []
        return columns, payload
    except (json.JSONDecodeError, TypeError, IndexError):
        return [], {}


def _terminal_sse(
    terminal_status: str,
    content: str,
    *,
    payload: Optional[dict] = None,
) -> str:
    final_payload = dict(payload or {})
    final_payload.setdefault("response_type", "answer")
    final_payload.setdefault("content", content)
    final_payload["terminal_status"] = terminal_status
    return _sse({
        "type": "final",
        "step": 1,
        "is_final": True,
        "terminal_status": terminal_status,
        "payload": final_payload,
    })


async def _generate_friendly_summary(
    action: str,
    chart_type: str,
    title: str,
    row_count: int,
    columns: list[str],
    prompt: str,
) -> str:
    """Generate friendly, dynamic user response via LLM."""
    try:
        llm = get_llm_lite()

        cols_str = ", ".join(columns[:5]) + ("..." if len(columns) > 5 else "")

        user_msg = f"""Generate a friendly, conversational 1-sentence message for a BI dashboard user.

Action: {'Updated' if action == 'modified' else 'Created'}
Chart type: {chart_type}
Title: {title}
Data: {row_count} rows with columns ({cols_str})
User request: "{prompt}"

Write as if you're an AI assistant celebrating the chart creation. Be warm, brief, mention what the chart shows. No markdown."""

        response = await llm.ainvoke([
            {"role": "user", "content": user_msg}
        ])

        summary = (response.content or "").strip()
        return summary if summary else f"Created {chart_type}: {title}"

    except Exception as e:
        logger.debug(f"summary_gen_error: {e}")
        return f"Created {chart_type}: {title}"


async def _generate_title_for_modification(
    user_prompt: str,
    old_title: str,
    columns: list[str],
    sql_query: str,
) -> str:
    """Generate updated title reflecting modification context."""
    try:
        llm = get_llm_lite()
        cols_str = ", ".join(columns[:5]) + ("..." if len(columns) > 5 else "")

        user_msg = f"""Given a user's modification request and the old widget title, generate an updated chart title.

Old Title: "{old_title}"
User Request: "{user_prompt}"
New Data Columns: {cols_str}
Context: User wants to UPDATE the existing widget, not create a new one.

Generate a concise title (max 8 words) that reflects the modification while keeping the concept recognizable.
Only return the title, no quotes or explanation."""

        response = await llm.ainvoke([
            {"role": "user", "content": user_msg}
        ])

        new_title = (response.content or "").strip().strip('"\'')
        return new_title if new_title and len(new_title) > 0 else old_title

    except Exception as e:
        logger.debug(f"title_update_error: {e}")
        return old_title


async def _extract_alert_modification(
    query: str,
    pending_alert: Optional[dict] = None,
    llm: Optional[Any] = None,
) -> dict:
    """
    Extract alert parameter modifications from natural language using LLM.
    
    Leverages pending alert context to understand multi-turn modifications and follow-ups.
    For example, understands "change it to 1000" by knowing the current pending threshold.
    
    Args:
        query: User's modification request
        pending_alert: Current pending alert config dict (for context). If None, returns empty dict.
        llm: LLM instance (optional; uses get_llm() if None)
        
    Returns:
        Dict with any detected modifications: {cooldown_seconds, threshold, operator, add_emails, remove_emails}
        Returns empty dict {} if no modifications detected or pending_alert is None.
    """
    if not pending_alert:
        logger.debug("_extract_alert_modification: no pending_alert context, skipping LLM extraction")
        return {}
    
    query = query.strip()
    if not query:
        return {}
    
    try:
        if llm is None:
            llm = get_llm_lite()  # Use faster model for extraction task
    except Exception as e:
        logger.warning(f"_extract_alert_modification: failed to get LLM, returning empty: {e}")
        return {}
    
    # Build current state summary from pending alert
    op_display = {">": "greater than", "<": "less than", ">=": "at or above", "<=": "at or below", "==": "equal to"}
    current_operator_desc = op_display.get(pending_alert.get("operator", ">"), pending_alert.get("operator", ">"))
    
    current_state = f"""Current pending alert:
- Widget: {pending_alert.get('widget_title', 'Unknown')}
- Threshold: {pending_alert.get('threshold', 'N/A')}
- Condition: Value {current_operator_desc} threshold
- Cooldown: {pending_alert.get('cooldown_seconds', 300)} seconds ({pending_alert.get('cooldown_seconds', 300) // 60} minutes)
- Recipients: {', '.join(pending_alert.get('recipient_emails', [])) if pending_alert.get('recipient_emails') else 'Owner only'}"""
    
    sys_msg = """Extract alert modifications from user's natural language request.
Return ONLY valid JSON (no markdown). If no modifications detected, return: {}

Fields to extract:
- threshold: numeric value (e.g., "change to 5000", "lower to 1000")
- operator: ">" | "<" | ">=" | "<=" | "==" (e.g., "above 5000" → ">")
- cooldown_seconds: duration in seconds (e.g., "2 minutes" → 120, "every 10 mins" → 600)
- add_emails: array of email addresses to add
- remove_emails: array of email addresses to remove

Semantic mappings:
- Cooldown synonyms: timing, interval, frequency, rate, "how often", "check when", "every X", "wait X"
- Direction: "higher/up" → increase threshold, "lower/down" → decrease threshold
- Frequency: "more often/sensitive/less annoying" → shorter cooldown, "less often/less annoying" → longer cooldown
- Operators: above/more/exceeds → >, below/less → <, at least → >=, at most → <=, equals → ==

Examples:
- "Change to 5000" → {"threshold": 5000}
- "Timing 2 minutes" → {"cooldown_seconds": 120}
- "Check more often" (current 300s) → {"cooldown_seconds": 120}
- "Less frequent" (current 300s) → {"cooldown_seconds": 600}
- "Add bob@example.com" → {"add_emails": ["bob@example.com"]}
- "Stop notifying alice" → {"remove_emails": ["alice@example.com"]}"""

    operator_guide = """Operators: above/exceeds/more → >, below/falls → <, at least → >=, at most → <=, exactly → ==
Cooldown phrases: timing, interval, frequency, rate, "every X", "wait X", "notify X", "how often"
Frequency semantics: "more often" = shorter cooldown, "less often" = longer cooldown"""

    user_msg = f"""{current_state}

{operator_guide}

User request: "{query}"
Extract modifications as JSON only."""

    try:
        response = await llm.ainvoke([
            {"role": "system", "content": sys_msg},
            {"role": "user", "content": user_msg},
        ])

        raw = (response.content or "").strip()
        
        # Handle markdown code blocks if LLM wraps response
        if raw.startswith("```json"):
            raw = raw[7:]
        if raw.startswith("```"):
            raw = raw[3:]
        if raw.endswith("```"):
            raw = raw[:-3]
        raw = raw.strip()
        
        if raw == "{}":
            logger.debug("_extract_alert_modification: LLM detected no modifications")
            return {}
        
        mods = json.loads(raw)
        
        # Validate extracted modifications
        if not isinstance(mods, dict):
            logger.debug(f"_extract_alert_modification: LLM response not a dict: {type(mods)}")
            return {}
        
        # Type validation and conversion
        result = {}
        
        if "threshold" in mods:
            try:
                result["threshold"] = float(mods["threshold"])
                logger.debug(f"_extract_alert_modification: extracted threshold={result['threshold']}")
            except (ValueError, TypeError):
                logger.warning(f"_extract_alert_modification: invalid threshold value: {mods['threshold']}")
        
        if "operator" in mods:
            op = str(mods["operator"]).strip()
            if op in (">", "<", ">=", "<=", "=="):
                result["operator"] = op
                logger.debug(f"_extract_alert_modification: extracted operator={op}")
            else:
                logger.warning(f"_extract_alert_modification: invalid operator: {op}")
        
        if "cooldown_seconds" in mods:
            try:
                result["cooldown_seconds"] = int(mods["cooldown_seconds"])
                logger.debug(f"_extract_alert_modification: extracted cooldown_seconds={result['cooldown_seconds']}")
            except (ValueError, TypeError):
                logger.warning(f"_extract_alert_modification: invalid cooldown_seconds: {mods['cooldown_seconds']}")
        
        if "add_emails" in mods and isinstance(mods["add_emails"], list):
            emails = [e.strip() for e in mods["add_emails"] if e and isinstance(e, str)]
            if emails:
                result["add_emails"] = emails
                logger.debug(f"_extract_alert_modification: extracted add_emails={emails}")
        
        if "remove_emails" in mods and isinstance(mods["remove_emails"], list):
            emails = [e.strip() for e in mods["remove_emails"] if e and isinstance(e, str)]
            if emails:
                result["remove_emails"] = emails
                logger.debug(f"_extract_alert_modification: extracted remove_emails={emails}")
        
        logger.info(f"_extract_alert_modification: success, mods={list(result.keys())}")
        return result

    except json.JSONDecodeError as e:
        logger.warning(f"_extract_alert_modification: JSON parse error from LLM: {e}\nRaw response: {raw}")
        return {}
    except Exception as e:
        logger.error(f"_extract_alert_modification: LLM call error: {e}", exc_info=True)
        return {}


async def _extract_alert_params_from_query(
    query: str,
    all_widgets: list,
    llm: Any,
) -> Optional[dict]:
    """Extract alert parameters from natural language using LLM.
    Returns {widget_id, widget_title, threshold, operator, cooldown_seconds} or None if not alert or params missing."""
    query_lower = query.lower().strip()
    alert_keywords = ("alert", "notify", "when", "threshold", "monitor", "trigger", "if ")

    if not any(kw in query_lower for kw in alert_keywords):
        return None

    if not all_widgets:
        return None

    widget_titles = [f"- {w.id}: {w.title}" for w in all_widgets]
    widgets_context = "\n".join(widget_titles)

    sys_msg = """You are an alert parameter extractor for a BI dashboard.
From the user's message, extract:
1. Widget name or ID they're referring to
2. The numeric threshold value
3. The comparison operator
4. Any email addresses mentioned (array)
5. Cooldown in seconds (optional, default 300). Look for patterns like "2 minutes", "2 mins", "120 seconds", etc.

Return ONLY valid JSON (no markdown, no explanation): {"widget_name": "...", "threshold": number, "operator": ">" | "<" | ">=" | "<=" | "==", "emails": [...], "cooldown_seconds": number_or_null}"""

    operator_guide = """Operator mapping:
- 'greater than', 'more than', 'exceeds', 'above', 'goes above' → >
- 'less than', 'drops below', 'falls below', 'below' → <
- 'at least', 'no less than' → >=
- 'at most', 'no more than' → <=
- 'equals', 'exactly' → ==

Cooldown examples:
- '2 minutes', '2 mins' → 120 seconds
- '5 minutes', '5 mins' → 300 seconds
- '120 seconds' → 120 seconds
- '1 minute' → 60 seconds
- Not mentioned → return null (will use default 300s)"""

    user_msg = f"""Available widgets:
{widgets_context}

{operator_guide}

User request: "{query}"

Extract the widget name, threshold value, operator, emails, and cooldown. Return only the JSON."""

    try:
        response = await llm.ainvoke([
            {"role": "system", "content": sys_msg},
            {"role": "user", "content": user_msg},
        ])

        raw = (response.content or "").strip()
        params = json.loads(raw)

        if not params.get("widget_name") or params.get("threshold") is None or not params.get("operator"):
            logger.debug(f"alert_extraction_incomplete: {params}")
            return None

        widget_name_search = str(params["widget_name"]).lower().strip()
        matching_widget = None

        for w in all_widgets:
            if w.title.lower() == widget_name_search or str(w.id) == widget_name_search:
                matching_widget = w
                break

        if not matching_widget:
            for w in all_widgets:
                if widget_name_search in w.title.lower():
                    matching_widget = w
                    break

        if not matching_widget:
            logger.debug(f"alert_widget_not_found: searched={widget_name_search}, available={[w.title for w in all_widgets]}")
            return None

        cooldown_seconds = 300
        if params.get("cooldown_seconds") is not None:
            try:
                cooldown_seconds = int(params["cooldown_seconds"])
            except (ValueError, TypeError):
                cooldown_seconds = 300

        return {
            "widget_id": matching_widget.id,
            "widget_title": matching_widget.title,
            "threshold": float(params["threshold"]),
            "operator": params["operator"],
            "cooldown_seconds": cooldown_seconds,
            "additional_emails": [e.strip() for e in params.get("emails", []) if e.strip()],
        }

    except json.JSONDecodeError as e:
        logger.debug(f"alert_json_parse_error: {e}")
        return None
    except Exception as e:
        logger.debug(f"alert_extraction_error: {e}")
        return None


async def _create_alert_from_config(
    db: AsyncSession,
    current_user: User,
    session_id: int,
    background_tasks: BackgroundTasks,
) -> dict:
    """Create alert from pending config in session."""
    try:
        result = await db.execute(
            select(DashboardChatSession).where(DashboardChatSession.id == session_id)
        )
        session = result.scalar_one_or_none()

        if not session or not session.pending_alert_config:
            return {
                "type": "alert_response",
                "status": "error",
                "message": "No pending alert found. Please describe the alert you want to create.",
            }

        try:
            pending = json.loads(session.pending_alert_config)
        except json.JSONDecodeError:
            return {
                "type": "alert_response",
                "status": "error",
                "message": "Error reading pending alert. Please try again.",
            }

        try:
            alert_data = AlertCreate(
                widget_id=pending["widget_id"],
                operator=pending["operator"],
                threshold=float(pending["threshold"]),
                cooldown_seconds=int(pending.get("cooldown_seconds", 300)),
                name=pending["alert_name"],
                email_enabled=1 if pending.get("send_email") else 0,
                recipient_emails=pending.get("recipient_emails"),
            )
            result = await create_alerts(
                alert_data=alert_data,
                background_tasks=background_tasks,
                db=db,
                current_user=current_user,
            )

            # Use direct SQL update to avoid greenlet issues with ORM object access
            await db.execute(
                update(DashboardChatSession)
                .where(DashboardChatSession.id == session_id)
                .values(pending_alert_config=None)
            )
            await db.commit()

            op_labels = {">": "goes above", "<": "drops below", ">=": "rises to or above", "<=": "drops to or below", "==": "equals"}
            op_label = op_labels.get(pending["operator"], pending["operator"])

            recipients = pending.get("recipient_emails", [])
            recipients_text = ""
            if pending.get("send_email") and recipients:
                recipients_text = f" Will send to: {', '.join(recipients)}."

            alert_msg = (
                f"✓ Alert created on **{pending['widget_title']}** — "
                f"you'll be notified when the value {op_label} **{int(pending['threshold'])}**.{recipients_text}"
            )

            logger.info(f"alert_created: widget={pending['widget_title']}, threshold={pending['threshold']}, email_enabled={pending.get('send_email')}, recipients={recipients}")

            return {
                "type": "alert_response",
                "status": "created",
                "message": alert_msg,
            }

        except Exception as e:
            logger.error(f"alert_creation_error: {e}", exc_info=True)
            return {
                "type": "alert_response",
                "status": "error",
                "message": f"Error creating alert: {_safe_exception_message(e)}",
            }

    except Exception as e:
        logger.error(f"alert_creation_handler_error: {e}", exc_info=True)
        return {
            "type": "alert_response",
            "status": "error",
            "message": f"Error: {_safe_exception_message(e)}",
        }


async def _build_dashboard_context_text(
    dashboard_id: int,
    session_id: int,
    db: AsyncSession,
    focus_widget_id: Optional[int],
    current_user: User,
) -> str:
    """Build full dashboard context for informational queries.
    Includes: dashboard name, widgets with SQL + first 5 rows, chat history, available tables."""
    result = await db.execute(select(Dashboard).where(Dashboard.id == dashboard_id))
    dashboard = result.scalar_one_or_none()
    dashboard_name = dashboard.name if dashboard else "Unknown Dashboard"

    result = await db.execute(
        select(DashboardWidget).where(DashboardWidget.dashboard_id == dashboard_id)
    )
    widgets = result.scalars().all()
    widget_context_list = []

    for widget in widgets:
        sql_query = "No SQL query available."
        data_sample = []
        if widget.chart_id:
            result = await db.execute(select(Chart).where(Chart.id == widget.chart_id))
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
        widget_context_list.append({
            "widget_id": widget.id,
            "title": widget.title,
            "sql_query": sql_query,
            "data_sample": data_sample,
        })

    focus_widget_str = "No specific widget is in focus."
    if focus_widget_id:
        result = await db.execute(
            select(DashboardWidget).where(DashboardWidget.id == focus_widget_id)
        )
        focus_widget = result.scalar_one_or_none()
        if focus_widget:
            focus_widget_str = f"The user is focused on widget {focus_widget.id}: '{focus_widget.title}'."

    result = await db.execute(
        select(DashboardChatMessage)
        .where(DashboardChatMessage.session_id == session_id)
        .order_by(DashboardChatMessage.created_at.desc())
        .limit(5)
    )
    history_models = result.scalars().all()
    chat_history_str = "\n".join(
        [f"{msg.message_type}: {msg.content}" for msg in reversed(history_models)]
    )

    return f"""
Dashboard Name: {dashboard_name}
Focus Widget: {focus_widget_str}
All Widgets on Dashboard: {json.dumps(widget_context_list)}
Recent Chat History:
{chat_history_str}
"""


async def _handle_alert_creation(
    dashboard_id: int,
    prompt: str,
    db: AsyncSession,
    current_user: User,
    session_id: int,
    all_widgets: list,
) -> dict:
    """Route alert creation requests through preview → confirmation flow.
    Uses LLM to extract widget, threshold, operator from natural language."""
    try:
        if not all_widgets:
            return {
                "type": "alert_response",
                "status": "error",
                "message": "No widgets found on dashboard to create alert for.",
            }

        llm = get_llm()
        params = await _extract_alert_params_from_query(prompt, all_widgets, llm)

        if not params:
            widget_list = ", ".join([f"'{w.title}'" for w in all_widgets[:3]])
            if len(all_widgets) > 3:
                widget_list += f", and {len(all_widgets) - 3} more"

            alert_msg = (
                f"I can help you set up an alert. Here's what I found:\n\n"
                f"Available widgets: {widget_list}\n\n"
                f"Please clarify:\n"
                f"1. Which widget? (e.g., '{all_widgets[0].title}')\n"
                f"2. What threshold value?\n"
                f"3. Operator? (above/below/equals)\n\n"
                f"Example: 'alert me when Revenue goes above 5000'"
            )

            return {
                "type": "alert_response",
                "status": "pending_config",
                "message": alert_msg,
                "session_id": session_id,
            }

        widget_id = params["widget_id"]
        widget_title = params["widget_title"]
        threshold = params["threshold"]
        operator = params["operator"]
        cooldown_seconds = params.get("cooldown_seconds", 300)
        additional_emails = params.get("additional_emails", [])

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

        owner_emails = current_user.get_notification_emails() if current_user else []
        all_recipients = list(set(owner_emails + additional_emails))
        all_recipients.sort()

        op_display = {">": "Above", "<": "Below", ">=": "At or Above", "<=": "At or Below", "==": "Equals"}.get(operator, operator)
        alert_name = f"{widget_title} {op_display} {int(threshold)}"

        op_labels = {">": "goes above", "<": "drops below", ">=": "rises to or above", "<=": "drops to or below", "==": "equals"}
        op_label = op_labels.get(operator, operator)

        current_note = ""
        if current_value is not None:
            fmt_val = f"{current_value:,.0f}"
            if would_trigger_now:
                current_note = f" (current: **{fmt_val}**, triggers now)"
            else:
                current_note = f" (current: **{fmt_val}**, won't trigger yet)"

        recipients_text = ""
        if all_recipients:
            recipients_text = f"\nNotify: {', '.join(all_recipients)}"

        cooldown_mins = cooldown_seconds // 60
        cooldown_display = f"{cooldown_mins} minute{'s' if cooldown_mins != 1 else ''}" if cooldown_seconds % 60 == 0 else f"{cooldown_seconds} seconds"

        alert_msg = (
            f"Alert Preview:\n\n"
            f"Widget: **{widget_title}**\n"
            f"Condition: Value {op_label} **{int(threshold)}**{current_note}\n"
            f"Alert name: {alert_name}\n"
            f"Cooldown: {cooldown_display}{recipients_text}\n\n"
            f"Reply 'yes' to create, or provide more details to adjust."
        )

        result = await db.execute(
            select(DashboardChatSession).where(DashboardChatSession.id == session_id)
        )
        session = result.scalar_one_or_none()
        if session:
            pending_config = {
                "widget_id": widget_id,
                "widget_title": widget_title,
                "operator": operator,
                "threshold": threshold,
                "alert_name": alert_name,
                "cooldown_seconds": cooldown_seconds,
                "send_email": True if all_recipients else False,
                "recipient_emails": all_recipients,
            }
            # Use direct SQL update to avoid greenlet issues with ORM object access
            await db.execute(
                update(DashboardChatSession)
                .where(DashboardChatSession.id == session_id)
                .values(pending_alert_config=json.dumps(pending_config))
            )
            await db.commit()
            logger.info(f"alert_preview_saved: widget={widget_title}, threshold={threshold}, operator={operator}, emails={owner_emails}")

        return {
            "type": "alert_response",
            "status": "pending_config",
            "message": alert_msg,
            "session_id": session_id,
        }

    except Exception as e:
        logger.error(f"alert_creation_error: {e}", exc_info=True)
        return {
            "type": "alert_response",
            "status": "error",
            "message": f"Error processing alert request: {_safe_exception_message(e)}",
        }


@router.post("/dashboards/{dashboard_id}/assist/stream")
async def dashboard_ai_assist_stream(
    dashboard_id: int,
    req_body: DashboardChatRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Capture auth user while request-scoped get_db (auth) is still open.
    # Inside the SSE generator, Depends(get_current_user)'s session is closed.
    dash_user_id = int(getattr(current_user, "id", 0) or 0)
    dash_company_code = str(getattr(current_user, "company_id", None) or "")
    dash_username = str(getattr(current_user, "username", None) or "")
    dash_user_name = (
        str(getattr(current_user, "name", None) or "") or dash_username
    ).strip()
    dash_is_admin = current_user.is_admin()

    dashboard_session_id: int = 0
    connection: Any = None
    is_proxy_connection = False
    schema_to_use: str | None = None

    async def event_generator() -> AsyncGenerator[str, None]:
        nonlocal dashboard_session_id, connection, is_proxy_connection, schema_to_use, dash_company_code

        try:
            stream_user = await _user_for_stream_turn(db, dash_user_id)

            async def _bound_stream_user() -> User:
                return await _user_for_stream_turn(db, dash_user_id)

            # ── 1. LOAD DASHBOARD + RBAC ──────────────────────────────────────
            result = await db.execute(select(Dashboard).where(Dashboard.id == dashboard_id))
            dashboard = result.scalar_one_or_none()
            if not dashboard:
                raise HTTPException(status_code=404, detail="Dashboard not found.")
            # Cache dashboard attributes immediately to avoid greenlet issues
            dashboard_name = dashboard.name
            permission = await calculate_effective_permission(stream_user, dashboard, db)
            if not permission:
                raise HTTPException(status_code=403, detail="Access denied.")

            # ── 2. SESSION + CHAT HISTORY ──────────────────────────────────────
            result = await db.execute(
                select(DashboardChatSession).where(
                    DashboardChatSession.dashboard_id == dashboard_id,
                    DashboardChatSession.user_id == dash_user_id,
                )
            )
            session = result.scalar_one_or_none()
            if not session:
                session = DashboardChatSession(
                    dashboard_id=dashboard_id, user_id=dash_user_id,
                    session_name=f"Chat for Dashboard {dashboard_id}",
                )
                db.add(session)
                await db.commit()
                await db.refresh(session)
            dashboard_session_id = session.id
            # Cache critical attributes before async ops break greenlet
            session_focus_widget_id = session.focus_widget_id
            session_pending_alert_config = session.pending_alert_config
            resume_answer = getattr(req_body, "resume_answer", None)

            logger.info(
                "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] ENTRY — "
                "dashboard_id=%d name=%r user_id=%d query=%r focus_widget_id=%s "
                "pending_alert=%s resume_answer=%s",
                603, dashboard_id, dashboard_name, dash_user_id,
                req_body.prompt[:120], session_focus_widget_id,
                bool(session_pending_alert_config), bool(resume_answer),
            )

            # ── 3. CHECK FOR PENDING ALERT (must reach agent for confirmation) ──
            # Skip conversational fast-path if user is confirming a pending alert
            has_pending_alert = bool(session and session_pending_alert_config)
            confirmation_keywords = ("yes", "confirm", "ok", "sure", "go ahead", "create", "do it", "proceed")
            is_confirmation = any(kw in req_body.prompt.lower() for kw in confirmation_keywords)
            if has_pending_alert:
                logger.info(
                    "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] ALERT — "
                    "pending_alert_config=%s is_confirmation=%s",
                    612, session_pending_alert_config, is_confirmation,
                )

            # ── 3.5. CONVERSATIONAL CHECK (skip if pending alert) ───────────────
            if resume_answer is None and not has_pending_alert:
                is_conv, conv_response = await is_conversational_query(req_body.prompt)
                logger.info(
                    "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] CONV_CHECK — "
                    "is_conversational=%s response_len=%d",
                    632, is_conv, len(conv_response or ""),
                )
                if is_conv and conv_response:
                    yield _sse({"type": "thinking", "node": "assistant", "message": "..."})
                    yield _sse({"type": "node_complete", "node": "assistant"})
                    db.add(DashboardChatMessage(
                        session_id=dashboard_session_id, dashboard_id=dashboard_id,
                        message_type="user", content=req_body.prompt,
                    ))
                    db.add(DashboardChatMessage(
                        session_id=dashboard_session_id, dashboard_id=dashboard_id,
                        message_type="assistant", content=conv_response,
                    ))
                    await db.commit()
                    final_payload = DashboardChatResponse(
                        response_type="answer", content=conv_response,
                    ).model_dump(mode="json")
                    yield _sse({"type": "final", "step": 1, "is_final": True, "payload": final_payload})
                    return

            # ── 3.5. INTENT CLASSIFICATION (determine if creation vs modification) ─
            intent_result = await dashboard_ai_intent_classifier(
                dashboard_id, req_body, db, stream_user,
                has_pending_alert=has_pending_alert,
                pending_alert_config=session_pending_alert_config,
            )
            prompt_lower = req_body.prompt.lower().strip()

            creation_keywords = ("create", "add ", "new widget", "new chart", "new graph")
            intent_is_modification = bool(intent_result.is_modification)
            is_creation_intent = (
                not intent_is_modification
                and any(kw in prompt_lower for kw in creation_keywords)
            )

            # Check for alert intent (will handle after loading widgets)
            is_alert_intent = getattr(intent_result, "alert_intent", False)

            # Fallback: explicit alert keyword detection in case classifier misses it
            alert_keywords = ("alert", "notify", "when", "monitor", "trigger", "threshold")
            if not is_alert_intent and any(kw in prompt_lower for kw in alert_keywords):
                is_alert_intent = True
                logger.info(
                    "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] ALERT_FALLBACK — "
                    "classifier missed alert, detected via keywords: %s",
                    664, [kw for kw in alert_keywords if kw in prompt_lower],
                )

            logger.info(
                "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] INTENT_CLASSIFIER — "
                "is_modification=%s is_creation_intent=%s is_alert_intent=%s "
                "creation_keywords_in_query=%s",
                660, intent_result.is_modification, is_creation_intent, is_alert_intent,
                [kw for kw in creation_keywords if kw in prompt_lower],
            )
            
            # ── 3.7. EARLY EXIT FOR INFORMATIONAL QUERIES ───────────────────────
            # SKIP if this is a resume answer (continuation from interrupt)
            # SKIP if this is a creation query (must go to graph)
            # SKIP if this is an alert (must go to graph)
            if resume_answer is not None or is_creation_intent or is_alert_intent:
                logger.info(
                    "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] SKIP_INFO_CHECK — "
                    "resume=%s creation=%s alert=%s",
                    670, resume_answer is not None, is_creation_intent, is_alert_intent,
                )
                is_informational_intent = False
            else:
                # STRICT detection: only catch pure summaries/analysis, NOT modifications
                # Modifications like "update to show...", "change to...", "filter by..." are NOT informational
                modification_keywords = ("update", "change", "modify", "filter", "only", "add", "remove", "exclude", "include", "limit", "restrict", "narrow")
                has_modification_keyword = any(kw in prompt_lower for kw in modification_keywords)
                
                # Informational = asking about current state/data, NOT asking to change something
                # Examples: "what is...", "show me total", "summarize", "analyze dashboard", "tell me about widget"
                # NOT: "update widget to show...", "filter to last month", "change to only..."
                informational_keywords = (
                    "what", "how many", "total", "revenue", "summarize", "summary", "overview",
                    "explain", "analyze", "analysis", "report", "breakdown", "distribution",
                    # Conversational/descriptive queries (Issue #4 fix)
                    "tell me about", "describe", "give me info", "info about", "info on",
                    "tell me", "show me info", "what is", "what are the"
                )
                is_informational_intent = any(kw in prompt_lower for kw in informational_keywords) and not has_modification_keyword
                logger.info(
                    "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] INFO_CHECK — "
                    "has_mod_keyword=%s info_kw_in_query=%s is_informational=%s",
                    683, has_modification_keyword,
                    [kw for kw in informational_keywords if kw in prompt_lower],
                    is_informational_intent,
                )
            
            if is_informational_intent:
                logger.info(
                    "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] INFO_DETECTED — "
                    "will_handle_informatively query=%r",
                    685, prompt_lower[:120],
                )
                # Will handle this after building dashboard context

            # ── 4. CHAT HISTORY ────────────────────────────────────────────────
            result = await db.execute(
                select(DashboardChatMessage)
                .where(DashboardChatMessage.session_id == dashboard_session_id)
                .order_by(DashboardChatMessage.created_at.asc())
            )
            chat_history = []
            for msg in result.scalars().all():
                chat_history.append({"role": msg.message_type, "content": msg.content})

            # ── 5. RESOLVE CONNECTION ──────────────────────────────────────────
            connection_id_to_use = req_body.connection_id
            if not connection_id_to_use:
                result = await db.execute(
                    select(Chart).join(DashboardWidget, Chart.id == DashboardWidget.chart_id)
                    .where(DashboardWidget.dashboard_id == dashboard_id).limit(1)
                )
                first_chart = result.scalar_one_or_none()
                if first_chart and first_chart.connection_id:
                    connection_id_to_use = first_chart.connection_id
            if not connection_id_to_use:
                raise ValueError("No data source found for this dashboard. Please select a connection.")
            result = await db.execute(select(Connection).where(Connection.id == connection_id_to_use))
            orm_connection = result.scalar_one_or_none()
            if not orm_connection:
                raise ValueError(f"Connection {connection_id_to_use} not found.")
            stream_user = await _bound_stream_user()
            conn_permission = await calculate_connection_permission(stream_user, orm_connection, db)
            if not conn_permission:
                raise HTTPException(status_code=403, detail="Access denied to connection.")
            connection = _connection_runtime_view(orm_connection)
            is_proxy_connection = is_remote_query_proxy_connection(connection)
            schema_to_use = getattr(connection, "schema_name", None)
            dash_company_code = resolve_assist_company_code(stream_user, connection)
            logger.info(
                "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] CONNECTION — "
                "id=%s is_proxy=%s schema=%s company_code=%s",
                742, connection_id_to_use, is_proxy_connection, schema_to_use,
                dash_company_code,
            )

            # ── 6. BUILD LANGCHAIN_DB + TABLE NAMES ───────────────────────────
            if is_proxy_connection:
                langchain_db, proxy_tables = await _prepare_proxy_assistant_langchain_db(
                    db=db, current_user=stream_user, connection=connection,
                    workflow_name="dashboard_ai_assistant",
                )
                cached_table_names = [t.get("table_name") for t in proxy_tables if t.get("table_name")]
            else:
                from services.agent_connection_utils import ensure_connection_pool_and_langchain_db
                langchain_db, _ = await ensure_connection_pool_and_langchain_db(
                    connection, schema_to_use=schema_to_use, lazy_table_reflection=True,
                )
                cached_table_names = await get_cached_table_names(
                    connection.id, langchain_db, user_id=dash_user_id,
                ) if langchain_db else []
                if cached_table_names:
                    cached_table_names = await _resolve_effective_table_names_with_timeout(
                        db=db, user=stream_user, connection=connection,
                        available_table_names=cached_table_names,
                        timeout_seconds=8.0, context_label="DASHBOARD_AI",
                    )
                    cached_table_names = await _sanitize_table_names_for_sql_db(
                        table_names=cached_table_names, sql_db=langchain_db,
                        context_label="DASHBOARD_AI", connection_id=connection.id, user_id=dash_user_id,
                    )
            from nlsql.agent_core.tools import register_langchain_db
            conn_id_int = int(connection.id) if connection.id else 0
            register_langchain_db(conn_id_int, langchain_db)
            logger.info(
                "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] TABLES — "
                "count=%d names=%s",
                772, len(cached_table_names), cached_table_names[:20],
            )

            # ── 7. DEPRECATED TABLES + COMPANY CONTEXT + FEEDBACK RULES ────────
            deprecated_tables = await _resolve_deprecated_tables_from_company_context(
                db, company_code=dash_company_code, user_id=dash_user_id, query_text=req_body.prompt,
            )
            rules = await get_relevant_rules(req_body.prompt, dash_company_code, connection.id, db=db)
            logger.info(
                "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] CONTEXT — "
                "deprecated_tables=%d rules=%d",
                779, len(deprecated_tables), len(rules),
            )

            # ── 8. WIDGET CONTEXT (for modification path) ──────────────────────
            focus_widget_id = session_focus_widget_id
            if req_body.widget_id:
                focus_widget_id = req_body.widget_id
            # Use direct SQL update to avoid greenlet issues with ORM object access
            # after long async operations (greenlet_spawn error)
            await db.execute(
                update(DashboardChatSession)
                .where(DashboardChatSession.id == dashboard_session_id)
                .values(focus_widget_id=req_body.widget_id)
            )
            await db.commit()
            stream_user = await _bound_stream_user()

            # ── 8.5. BUILD FULL DASHBOARD CONTEXT (ai_engine format) ──────────
            # Load all widgets with SQL + data samples — same format as old endpoint
            result = await db.execute(
                select(DashboardWidget).where(DashboardWidget.dashboard_id == dashboard_id)
            )
            all_widgets = result.scalars().all()
            logger.info(
                "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] ALL_WIDGETS — "
                "count=%d widget_ids=%s",
                809, len(all_widgets), [w.id for w in all_widgets],
            )

            # ── 8.2. HANDLE ALERT INTENT (now that we have widgets) ────────────
            alert_mod_handled = False
            if has_pending_alert and is_confirmation:
                # User confirming pending alert
                yield _sse({"type": "thinking", "node": "alert_handler", "message": "Creating alert..."})
                alert_result = await _create_alert_from_config(
                    db=db,
                    current_user=stream_user,
                    session_id=dashboard_session_id,
                    background_tasks=background_tasks,
                )
                alert_message = alert_result.get("message", "Alert created.")

                db.add(DashboardChatMessage(
                    session_id=dashboard_session_id, dashboard_id=dashboard_id,
                    message_type="user", content=req_body.prompt,
                ))
                db.add(DashboardChatMessage(
                    session_id=dashboard_session_id, dashboard_id=dashboard_id,
                    message_type="assistant", content=alert_message,
                ))
                await db.commit()

                # Return as final response (same format as conversational/widget responses)
                final_payload = DashboardChatResponse(
                    response_type="answer", content=alert_message,
                ).model_dump(mode="json")
                yield _sse({"type": "final", "step": 1, "is_final": True, "payload": final_payload})
                return

            if has_pending_alert and not is_confirmation:
                # User trying to modify pending alert
                # Parse pending config to pass context to LLM-based extraction
                try:
                    pending_config_dict = json.loads(session_pending_alert_config) if session_pending_alert_config else None
                except json.JSONDecodeError:
                    pending_config_dict = None
                
                llm_instance = get_llm_lite()
                mods = await _extract_alert_modification(req_body.prompt, pending_config_dict, llm_instance)
                if mods:
                    logger.info(
                        "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] ALERT_MOD — "
                        "modifying pending alert: mods=%s",
                        931, mods,
                    )
                    yield _sse({"type": "thinking", "node": "alert_handler", "message": "Updating alert preview..."})
                    try:
                        result = await db.execute(
                            select(DashboardChatSession).where(DashboardChatSession.id == dashboard_session_id)
                        )
                        session = result.scalar_one_or_none()
                        if session and session.pending_alert_config:
                            pending = json.loads(session.pending_alert_config)

                            # Apply modifications
                            if "cooldown_seconds" in mods:
                                pending["cooldown_seconds"] = mods["cooldown_seconds"]
                            if "threshold" in mods:
                                pending["threshold"] = mods["threshold"]
                            if "operator" in mods:
                                pending["operator"] = mods["operator"]
                            if "add_emails" in mods:
                                existing = set(pending.get("recipient_emails", []))
                                existing.update(mods["add_emails"])
                                pending["recipient_emails"] = list(existing)
                            if "remove_emails" in mods:
                                existing = set(pending.get("recipient_emails", []))
                                existing -= set(mods["remove_emails"])
                                pending["recipient_emails"] = list(existing)

                            # Rebuild alert name if threshold/operator changed
                            if "threshold" in mods or "operator" in mods:
                                op_display = {">": "Above", "<": "Below", ">=": "At or Above", "<=": "At or Below", "==": "Equals"}.get(pending["operator"], pending["operator"])
                                pending["alert_name"] = f"{pending['widget_title']} {op_display} {int(pending['threshold'])}"

                            # Format preview
                            cooldown_secs = pending.get("cooldown_seconds", 300)
                            cooldown_mins = cooldown_secs // 60
                            cooldown_display = f"{cooldown_mins} minute{'s' if cooldown_mins != 1 else ''}" if cooldown_secs % 60 == 0 else f"{cooldown_secs} seconds"

                            recipients = pending.get("recipient_emails", [])
                            recipients_text = f"\nNotify: {', '.join(recipients)}" if recipients else ""

                            op_label = {">": "goes above", "<": "drops below", ">=": "rises to or above", "<=": "drops to or below", "==": "equals"}.get(pending["operator"], pending["operator"])
                            alert_msg = (
                                f"Alert Preview (Updated):\n\n"
                                f"Widget: **{pending['widget_title']}**\n"
                                f"Condition: Value {op_label} **{int(pending['threshold'])}**\n"
                                f"Alert name: {pending['alert_name']}\n"
                                f"Cooldown: {cooldown_display}{recipients_text}\n\n"
                                f"Reply 'yes' to create, or provide more details to adjust."
                            )

                            await db.execute(
                                update(DashboardChatSession)
                                .where(DashboardChatSession.id == dashboard_session_id)
                                .values(pending_alert_config=json.dumps(pending))
                            )
                            await db.commit()

                            yield _sse({"type": "alert_response", "status": "pending_config", "message": alert_msg})

                            db.add(DashboardChatMessage(
                                session_id=dashboard_session_id, dashboard_id=dashboard_id,
                                message_type="user", content=req_body.prompt,
                            ))
                            db.add(DashboardChatMessage(
                                session_id=dashboard_session_id, dashboard_id=dashboard_id,
                                message_type="assistant", content=alert_msg,
                            ))
                            await db.commit()

                            final_payload = DashboardChatResponse(
                                response_type="answer", content=alert_msg,
                            ).model_dump(mode="json")
                            yield _sse({"type": "final", "step": 1, "is_final": True, "payload": final_payload})
                            alert_mod_handled = True
                            return
                    except Exception as mod_err:
                        logger.error(f"alert_modification_error: {mod_err}", exc_info=True)

            # New alert request (check even if pending alert exists but mods didn't match)
            if is_alert_intent and not alert_mod_handled:
                # New alert request
                logger.info(
                    "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] ALERT_NEW — "
                    "starting alert creation flow query=%r widgets=%d",
                    841, prompt_lower[:80], len(all_widgets),
                )
                yield _sse({"type": "thinking", "node": "alert_handler", "message": "Processing alert request..."})
                alert_result = await _handle_alert_creation(
                    dashboard_id=dashboard_id,
                    prompt=req_body.prompt,
                    db=db,
                    current_user=stream_user,
                    session_id=dashboard_session_id,
                    all_widgets=all_widgets,
                )
                yield _sse(alert_result)

                db.add(DashboardChatMessage(
                    session_id=dashboard_session_id, dashboard_id=dashboard_id,
                    message_type="user", content=req_body.prompt,
                ))
                db.add(DashboardChatMessage(
                    session_id=dashboard_session_id, dashboard_id=dashboard_id,
                    message_type="assistant", content=alert_result.get("message", "Alert request processed."),
                ))
                await db.commit()
                return

            widget_context_list = []
            for widget in all_widgets:
                # Cache widget attributes immediately to avoid greenlet issues later
                widget_id = widget.id
                widget_title = widget.title
                sql_query = "No SQL query available."
                data_sample = []
                if widget.chart_id:
                    result = await db.execute(select(Chart).where(Chart.id == widget.chart_id))
                    chart = result.scalar_one_or_none()
                    if chart:
                        # Cache chart attributes immediately
                        if chart.sql_query:
                            sql_query = chart.sql_query
                        if chart.chart_data:
                            try:
                                parsed = json.loads(chart.chart_data)
                                rows = parsed.get("data", [])
                                data_sample = rows[:5]
                            except (json.JSONDecodeError, TypeError):
                                pass

                widget_context_list.append({
                    "widget_id": widget_id,
                    "title": widget_title,
                    "sql_query": sql_query,
                    "data_sample": data_sample,
                })

            # Focus widget string
            focus_widget_str = "No specific widget is in focus."
            if focus_widget_id:
                result = await db.execute(
                    select(DashboardWidget).where(DashboardWidget.id == focus_widget_id)
                )
                focus_widget = result.scalar_one_or_none()
                if focus_widget:
                    # Cache attributes immediately to avoid greenlet issues
                    fw_id = focus_widget.id
                    fw_title = focus_widget.title
                    focus_widget_str = f"The user is focused on widget {fw_id}: '{fw_title}'."
                    logger.info(
                        "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] FOCUS_WIDGET — "
                        "id=%d title=%r",
                        904, fw_id, fw_title,
                    )
                else:
                    logger.info(
                        "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] FOCUS_WIDGET — "
                        "not_found focus_id=%s",
                        906, focus_widget_id,
                    )

            # Chat history string
            chat_history_str = "\n".join([
                f"{msg.get('role', 'user')}: {msg.get('content', '')}"
                for msg in chat_history
            ])

            # Full dashboard context (ai_engine format)
            dashboard_context_text = f"""Dashboard Name: {dashboard_name}
Focus Widget: {focus_widget_str}
All Widgets on Dashboard: {json.dumps(widget_context_list, default=str)}
Available Database Tables: {cached_table_names or []}
Recent Chat History:
{chat_history_str or '[none]'}"""

            logger.info(
                "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] WIDGET_CTX — "
                "widgets_loaded=%d focus_widget_id=%s focus_str=%r",
                921, len(widget_context_list), focus_widget_id, focus_widget_str[:100],
            )

            # ── 8.3. EARLY EXIT FOR INFORMATIONAL QUERIES ────────────────────
            if is_informational_intent:
                yield _sse({"type": "thinking", "node": "dashboard_analyst", "message": "Analyzing dashboard..."})
                try:
                    analyst_prompt = f"""You are an AI business analyst reviewing a dashboard. Provide a clear, concise summary based ONLY on the dashboard context provided.

**Dashboard Context:**
{dashboard_context_text}

**User's Question:**
{req_body.prompt}

**Instructions:**
- Treat all dashboard data as complete and current
- Do NOT mention "sample", "limited", "partial", or "available" data
- Present findings as definitive facts based on the dashboard
- Be specific and data-driven

**Your Response:**"""

                    llm = get_llm()
                    llm_response = await llm.ainvoke([
                        {"role": "user", "content": analyst_prompt}
                    ])

                    answer_content = llm_response.content
                    if isinstance(answer_content, list):
                        for block in answer_content:
                            if isinstance(block, dict) and block.get("type") == "text":
                                answer_content = block.get("text", "").strip()
                                break
                            elif isinstance(block, str):
                                answer_content = block.strip()
                                break
                    answer_content = str(answer_content or "").strip()

                    if not answer_content:
                        answer_content = "I couldn't generate a summary. Please try rephrasing your question."

                    logger.info(
                        "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] INFO_RESPONSE — "
                        "len=%d preview=%r",
                        965, len(answer_content), answer_content[:120],
                    )

                    # Save to chat history
                    try:
                        db.add(DashboardChatMessage(
                            session_id=dashboard_session_id, dashboard_id=dashboard_id,
                            message_type="user", content=req_body.prompt,
                        ))
                        db.add(DashboardChatMessage(
                            session_id=dashboard_session_id, dashboard_id=dashboard_id,
                            message_type="assistant", content=answer_content,
                        ))
                        await db.commit()
                    except Exception as db_err:
                        logger.warning(f"chat_history_save_failed: {type(db_err).__name__}")
                        try:
                            await db.rollback()
                        except:
                            pass

                    final_payload = DashboardChatResponse(
                        response_type="answer", content=answer_content,
                    ).model_dump(mode="json")
                    yield _sse({"type": "final", "step": 1, "is_final": True, "payload": final_payload})
                    return

                except Exception as info_err:
                    logger.error(f"[DASHBOARD_AI] INFO_HANDLER_ERROR: {type(info_err).__name__}: {info_err}", exc_info=True)
                    error_msg = f"Analysis failed. Please try again."
                    yield _terminal_sse("SQL_GENERATION_FAILED", error_msg)
                    return

            # ── 8.4. CONTINUE TO GRAPH PIPELINE FOR DATA QUERIES ────────────────

            # If user references a widget by name, resolve it via LLM (skip for creation intent)
            resolved_widget_id = None
            if all_widgets and not is_creation_intent:
                resolved_widget_id = await _resolve_dashboard_widget_via_llm(
                    req_body.prompt, all_widgets, focus_widget_id, get_llm(),
                )
                logger.info(
                    "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] LLM_WIDGET_RESOLVE — "
                    "resolved_id=%s focus_widget_id=%s widget_count=%d",
                    1009, resolved_widget_id, focus_widget_id, len(all_widgets),
                )

            # Detect explicit new-widget requests — these must NOT use focus_widget_id
            is_explicit_creation = any(prompt_lower.startswith(s) for s in creation_keywords)
            has_modify_action = _dashboard_modify_keywords(prompt_lower) or intent_is_modification
            logger.info(
                "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] MOD_ACTION_CHECK — "
                "is_explicit_creation=%s has_modify_action=%s intent_is_modification=%s",
                1013, is_explicit_creation, has_modify_action, intent_is_modification,
            )

            widget_target_id = resolved_widget_id
            if req_body.widget_id and not is_creation_intent:
                widget_target_id = req_body.widget_id
            # Modification: focus widget, sole widget on dashboard, or LLM-resolved target
            if not widget_target_id and not is_explicit_creation and has_modify_action and not is_creation_intent:
                if focus_widget_id:
                    widget_target_id = focus_widget_id
                    logger.info(
                        "[DASHBOARD_AI] FOCUS_FALLBACK — focus_widget_id=%s",
                        focus_widget_id,
                    )
                elif len(all_widgets) == 1:
                    widget_target_id = all_widgets[0].id
                    logger.info(
                        "[DASHBOARD_AI] SINGLE_WIDGET_FALLBACK — widget_id=%s",
                        widget_target_id,
                    )
                else:
                    for w in all_widgets:
                        title = (w.title or "").lower().strip()
                        if title and title in prompt_lower:
                            widget_target_id = w.id
                            logger.info(
                                "[DASHBOARD_AI] TITLE_MATCH_FALLBACK — widget_id=%s title=%r",
                                widget_target_id,
                                w.title,
                            )
                            break
                    if not widget_target_id and any(
                        p in prompt_lower
                        for p in (
                            "update it", "update this", "change it", "change this",
                            "modify it", "the chart", "this chart", "this widget",
                        )
                    ):
                        widget_target_id = max(
                            all_widgets,
                            key=lambda w: int(getattr(w, "id", 0) or 0),
                        ).id
                        logger.info(
                            "[DASHBOARD_AI] PRONOUN_WIDGET_FALLBACK — widget_id=%s",
                            widget_target_id,
                        )
            elif is_creation_intent:
                widget_target_id = None

            logger.info(
                "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] WIDGET_TARGET — "
                "final_target=%s focus=%s explicit_create=%s",
                1022, widget_target_id, focus_widget_id, is_explicit_creation,
            )
            if widget_target_id and widget_target_id != focus_widget_id:
                # Use direct SQL update to avoid greenlet issues with ORM object access
                await db.execute(
                    update(DashboardChatSession)
                    .where(DashboardChatSession.id == dashboard_session_id)
                    .values(focus_widget_id=widget_target_id)
                )
                await db.commit()
                focus_widget_id = widget_target_id

            prior_sql = ""
            is_modification = False
            focus_widget = None
            if widget_target_id:
                result = await db.execute(
                    select(DashboardWidget).options(selectinload(DashboardWidget.chart))
                    .where(DashboardWidget.id == widget_target_id, DashboardWidget.dashboard_id == dashboard_id)
                )
                focus_widget = result.scalar_one_or_none()
                if focus_widget:
                    # Cache chart attributes immediately to avoid greenlet issues
                    if focus_widget.chart:
                        chart_sql_query = focus_widget.chart.sql_query
                        if chart_sql_query:
                            prior_sql = chart_sql_query
                        else:
                            logger.warning(
                                "[DASHBOARD_AI] modification_without_prior_sql: "
                                "widget_id=%s chart exists but no sql_query, running blind",
                                widget_target_id,
                            )
                    else:
                        logger.info(f"widget_no_chart: treating as new query")
                else:
                    logger.info(f"widget_target_not_found: id={widget_target_id}")

            if widget_target_id and not prior_sql:
                prior_sql = _prior_sql_from_widget_context(widget_target_id, widget_context_list)

            is_modification = bool(
                widget_target_id
                and not is_creation_intent
                and (prior_sql or intent_is_modification or has_modify_action)
            )
            if is_modification:
                focus_widget_id = widget_target_id
                logger.info(
                    "[DASHBOARD_AI] MODIFICATION_TARGET — widget_id=%s prior_sql_len=%d",
                    widget_target_id,
                    len(prior_sql or ""),
                )

            # Build widget context for graph (used for both modification and informational paths)
            widget_context = []
            if widget_target_id and focus_widget:
                widget_context.append({
                    "widget_id": widget_target_id,
                    "title": focus_widget.title or "",
                    "sql_query": prior_sql,
                })

            # ── 9. GRAPH STATE ─────────────────────────────────────────────────
            user_tz_hdr = request.headers.get("X-User-Timezone", "UTC")
            user_localtime_hdr = request.headers.get("X-User-Localtime", "")

            await ensure_checkpointer_setup()
            graph = get_graph()
            thread_id = f"dash_{dashboard_session_id}"

            from nlsql.state import NLSQLState

            # Check for resume (clarification answer)
            resume_answer = getattr(req_body, "resume_answer", None)
            is_resume = resume_answer is not None

            # Issue #2 fix: Load full schema from DB connection (dashboard-only)
            dashboard_full_schema = []
            try:
                from nlsql.agent_core.tools import get_langchain_db
                db_tool = get_langchain_db(int(connection.id))
                if hasattr(db_tool, 'get_table_names'):
                    dashboard_full_schema = db_tool.get_table_names() or []
                    logger.info(
                        "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] loaded_full_schema: %d tables",
                        1169, len(dashboard_full_schema),
                    )
            except Exception as schema_err:
                logger.warning(
                    "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] schema_load_failed: %s, using empty list",
                    1170, schema_err,
                )

            effective_table_list = list(dashboard_full_schema or cached_table_names or [])
            available_table_list = list(dashboard_full_schema or effective_table_list)
            jev_routing: dict[str, Any] = {}
            if not is_resume:
                jev_routing = await resolve_assist_jev_fallback_routing(
                    db=db,
                    connection=connection,
                    company_code=dash_company_code,
                    query=req_body.prompt,
                    effective_tables=effective_table_list,
                    available_tables=available_table_list,
                    log_prefix="DASHBOARD_AI",
                )

            config = {
                "recursion_limit": NLSQL_GRAPH_RECURSION_LIMIT,
                "configurable": {
                    "thread_id": thread_id,
                    "db": db,
                    "is_admin": dash_is_admin,
                    "connection": connection,
                    "user": stream_user,
                    "catalog_readiness": jev_routing.get("catalog_readiness"),
                    "catalog_snapshot": jev_routing.get("catalog_snapshot"),
                },
            }

            if is_resume:
                # Issue #5 fix: Restore widget context on resume
                pending_context = {}
                try:
                    session_result = await db.execute(
                        select(DashboardChatSession).where(DashboardChatSession.id == dashboard_session_id)
                    )
                    chat_session = session_result.scalar_one_or_none()
                    if chat_session and chat_session.pending_graph_context:
                        import json as _json
                        pending_context = _json.loads(chat_session.pending_graph_context) or {}
                except Exception as restore_err:
                    logger.warning(
                        "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] failed_to_restore_widget_context: %s",
                        1195, restore_err,
                    )

                # Restore widget context
                widget_target_id = pending_context.get("widget_target_id") or focus_widget_id
                is_modification = pending_context.get("is_dashboard_modification", False)
                prior_sql = pending_context.get("prior_sql", "")
                is_creation_intent = pending_context.get("is_creation_intent", False)

                logger.info(
                    "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] resuming_with_restored_context: "
                    "widget_id=%s is_mod=%s",
                    1196, widget_target_id, is_modification,
                )

                # Use aput_updates to resume with widget context preserved
                graph_input = Command(resume=resume_answer)
            else:
                graph_input: NLSQLState = {
                    "query": req_body.prompt,
                    "connection_id": str(connection.id),
                    "company_code": dash_company_code,
                    "user_id": str(dash_user_id),
                    "user_name": dash_user_name,
                    "user_tz": user_tz_hdr,
                    "user_localtime": user_localtime_hdr,
                    "db_session_id": dashboard_session_id,
                    "chat_history": chat_history,
                    "sql_only": True,
                    "is_dashboard_assist": True,
                    "is_dashboard_creation": is_creation_intent,
                    "bypass_interrupts": False,
                    "feedback_rules": rules or [],
                    "dashboard_widgets_context": widget_context,
                    # Issue #5 fix: Persist widget context through modifications + interrupts
                    "dashboard_id": dashboard_id,
                    "widget_target_id": widget_target_id,
                    "is_dashboard_modification": is_modification,
                    "prior_sql": prior_sql,
                    "focus_widget_id": focus_widget_id,
                    "replan_count": 0,
                    "sql_retry_count": 0,
                    "reflection_count": 0,
                    "planner_clarification_count": 0,
                    "structured_intent": {},
                    "generated_sql": "",
                    "validation_passed": False,
                    "validation_errors": [],
                    "grounded_tables": [],
                    "join_conditions": [],
                    "column_context": {},
                    "follow_up_type": "new",
                    "hints": {},
                    "early_sql": None,
                    "feedback_decision": None,
                    "feedback_examples": [],
                    "investigation_plan": {},
                    "execution_checklist": [],
                    "planner_context": {},
                    "plan_approved": None,
                    "assembled_context": None,
                    "intermediate_tables": [],
                    "join_planning_failed": False,
                    "join_guardrail_blocked": False,
                    "context_decision": None,
                    "clarification_pairs": [],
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
                logger.info(
                    "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] GRAPH_STATE — "
                    "is_dashboard_assist=True is_modification=%s is_creation=%s "
                    "prior_sql_len=%d widget_ctx=%d direct_jev_fallback=%s",
                    1200, is_modification, is_creation_intent,
                    len(prior_sql), len(widget_context),
                    graph_input.get("direct_simple_nlsql_fallback"),
                )
                use_jev_front_door = bool(
                    graph_input.get("direct_simple_nlsql_fallback")
                )
                if use_jev_front_door:
                    graph_input["is_dashboard_modification"] = False
                    graph_input["final_response"] = ""
                    if is_creation_intent:
                        graph_input["is_dashboard_creation"] = True
                        graph_input["planner_clarification_notes"] = []
                        graph_input["clarification_pairs"] = []
                    logger.info(
                        "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] ROUTE=jev_luna_direct "
                        "(phase1_breakdown → fallback_prepare → Jev-Luna) "
                        "is_modification=%s is_creation=%s prior_sql_len=%d",
                        1208, is_modification, is_creation_intent, len(prior_sql or ""),
                    )
                elif is_modification and not is_creation_intent:
                    logger.info(
                        "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] ROUTE=sql_modifier "
                        "(is_dashboard_modification=True, prior_sql_len=%d)",
                        1202, len(prior_sql or ""),
                    )
                    graph_input["is_dashboard_modification"] = True
                    graph_input["follow_up_type"] = "refine"
                    if prior_sql:
                        graph_input["prior_sql"] = prior_sql
                elif is_creation_intent:
                    logger.info(
                        "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] ROUTE=creation_path "
                        "(is_dashboard_creation=True)",
                        1207,
                    )
                    graph_input["is_dashboard_creation"] = True
                    # FIX: Clear cached final_response for new dashboard creation queries
                    # Prevents mini_explainer from reusing prior Q&A responses for new chart creation
                    graph_input["final_response"] = ""
                    # FIX: Clear prior clarifications to prevent planner from reusing old Q&A decisions
                    # For new widget creation, planner must ask fresh questions about the NEW query's intent
                    graph_input["planner_clarification_notes"] = []
                    graph_input["clarification_pairs"] = []
                else:
                    logger.info(
                        "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] ROUTE=normal_dashboard_assist "
                        "(phase1_breakdown → mini_explainer → supervisor)",
                        1208,
                    )

            modifier_column_context: dict[str, list[str]] = {}
            if (prior_sql or "").strip():
                modifier_column_context = await _dashboard_column_context_for_sql(
                    db=db,
                    connection=connection,
                    company_code=dash_company_code,
                    sql=prior_sql,
                    effective_tables=dashboard_full_schema or cached_table_names,
                )
            if not is_resume:
                graph_input["column_context"] = modifier_column_context

            # Persist user message
            db.add(DashboardChatMessage(
                session_id=dashboard_session_id, dashboard_id=dashboard_id,
                message_type="user", content=req_body.prompt,
            ))
            await db.commit()

            catalog_path_values: Optional[dict[str, Any]] = None
            mongo_assist_connection = _is_mongo_assist_connection(connection)
            if (
                not is_resume
                and not is_proxy_connection
                and (
                    mongo_assist_connection
                    or not jev_routing.get("direct_simple_nlsql_fallback")
                )
            ):
                try:
                    logger.info(
                        "[DASHBOARD_AI] catalog-direct attempt modification=%s widget=%s prior_sql_len=%d",
                        is_modification,
                        widget_target_id,
                        len(prior_sql or ""),
                    )
                    catalog_path_values = await _dashboard_try_catalog_sql(
                        db=db,
                        connection=connection,
                        company_code=dash_company_code,
                        query=req_body.prompt,
                        prior_sql=prior_sql,
                        effective_tables=dashboard_full_schema or cached_table_names,
                        chat_history=chat_history,
                        user_name=dash_user_name,
                        user_tz=user_tz_hdr,
                        user_localtime=user_localtime_hdr,
                    )
                    if (
                        catalog_path_values is not None
                        and is_modification
                        and (prior_sql or "").strip()
                    ):
                        cat_rows_first = list(catalog_path_values.get("query_result") or [])
                        cat_sql_first = (catalog_path_values.get("generated_sql") or "").strip()
                        if cat_sql_first and not cat_rows_first:
                            logger.warning(
                                "[DASHBOARD_AI] catalog modification 0 rows; retrying with repair hint",
                            )
                            catalog_path_values = await _dashboard_try_catalog_sql(
                                db=db,
                                connection=connection,
                                company_code=dash_company_code,
                                query=(
                                    f"{req_body.prompt.strip()}\n\n"
                                    "Update the prior widget SQL. Prior result had data; "
                                    "avoid filters that return zero rows unless the user asked.\n"
                                    f"Prior SQL:\n{prior_sql.strip()}"
                                ),
                                prior_sql=prior_sql,
                                effective_tables=dashboard_full_schema or cached_table_names,
                                chat_history=chat_history,
                                user_name=dash_user_name,
                                user_tz=user_tz_hdr,
                                user_localtime=user_localtime_hdr,
                            )
                except Exception as catalog_err:
                    logger.warning(
                        "[DASHBOARD_AI] catalog-direct failed%s: %s",
                        " (mongo — no SQL graph fallback)" if mongo_assist_connection else ", falling back to graph",
                        catalog_err,
                        exc_info=True,
                    )
                    if mongo_assist_connection:
                        catalog_path_values = _mongo_assist_unavailable_payload(
                            "Mongo analytics could not complete. Please retry after connection sync.",
                            reason="mongo_assist_exception",
                        )
                    else:
                        catalog_path_values = None
                if catalog_path_values is not None:
                    cat_rows = list(catalog_path_values.get("query_result") or [])
                    cat_sql = (catalog_path_values.get("generated_sql") or "").strip()
                    logger.info(
                        "[DASHBOARD_AI] catalog-direct path connection=%s sql_len=%d rows=%d",
                        connection.id,
                        len(cat_sql),
                        len(cat_rows),
                    )
                    if cat_sql and not cat_rows and not mongo_assist_connection:
                        if is_modification and (prior_sql or "").strip():
                            logger.info(
                                "[DASHBOARD_AI] catalog modification returned 0 rows; "
                                "keeping catalog SQL (widget=%s)",
                                widget_target_id,
                            )
                        else:
                            logger.warning(
                                "[DASHBOARD_AI] catalog-direct SQL returned 0 rows; "
                                "falling back to nlsql graph (modification=%s widget=%s)",
                                is_modification,
                                widget_target_id,
                            )
                            catalog_path_values = None

            final_values: dict[str, Any]
            event_count = 0
            interrupt_payload = None
            if catalog_path_values is not None:
                yield _sse({
                    "type": "thinking",
                    "node": "catalog_direct",
                    "message": _assist_catalog_thinking_message(
                        catalog_path_values,
                        surface="dashboard",
                    ),
                })
                yield _sse({"type": "node_complete", "node": "catalog_direct"})
                final_values = catalog_path_values
            elif mongo_assist_connection and not is_resume:
                logger.warning(
                    "[DASHBOARD_AI] mongo connection with no assist result — skipping SQL LangGraph",
                )
                yield _terminal_sse(
                    "SQL_GENERATION_FAILED",
                    (
                        "MongoDB dashboard analytics use mongo_kb or mongo_jev assist only. "
                        "Could not produce a pipeline for this request."
                    ),
                )
                return
            else:
                # ── 10. GRAPH STREAMING ─────────────────────────────────────────────
                logger.info(
                    "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] GRAPH_STREAM_START — "
                    "query=%r is_dashboard_assist=True is_dashboard_modification=%s "
                    "graph=%s thread=%s",
                    1239, req_body.prompt[:80],
                    is_modification,
                    type(graph).__name__, thread_id,
                )
                try:
                    async for event in graph.astream_events(graph_input, config=config, version="v2"):
                        event_count += 1
                        etype = event.get("event", "")
                        name = event.get("name", "")
                        data = event.get("data") or {}

                        if etype == "on_custom_event":
                            payload = data if isinstance(data, dict) else {}

                            if name in _START_EVENTS:
                                node = name.replace("_start", "")
                                yield _sse({"type": "thinking", "node": node, "message": payload.get("message", f"{node}...")})

                            elif name == "reasoning_token":
                                yield _sse({"type": "reasoning_token", "node": payload.get("node", ""), "content": payload.get("content", "")})

                            elif name in _COMPLETE_EVENTS:
                                node = name.replace("_complete", "").replace("_decision", "")
                                yield _sse({"type": "node_complete", "node": node})

                                snap = graph.get_state(config)
                                node_state = getattr(snap, "values", {}) or {}
                                if node == "mini_explainer":
                                    intent_class = node_state.get('intent_classification', {})
                                    logger.info(f"[MINI_EXPLAINER] is_data_query={intent_class.get('is_data_query')}, is_conversational={intent_class.get('is_conversational')}, follow_up={node_state.get('follow_up_type')}, is_dashboard_creation={node_state.get('is_dashboard_creation')}")
                                elif node == "feedback":
                                    logger.info(f"[FEEDBACK] decision={node_state.get('feedback_decision')}, early_sql={bool(node_state.get('early_sql'))}, hints_count={sum(len(v) for v in node_state.get('hints', {}).values())}")
                                elif "sql_modifier" in node:
                                    logger.info(f"[SQL_MODIFIER] follow_up={node_state.get('follow_up_type')}, is_modification={node_state.get('is_dashboard_modification')}")
                                elif node == "planner" or "plan" in node:
                                    logger.info(f"[PLANNER] replan_count={node_state.get('replan_count')}, plan_approved={node_state.get('plan_approved')}, tables={len(node_state.get('grounded_tables', []))}")
                                elif node == "grounding":
                                    logger.info(f"[GROUNDING] tables={node_state.get('grounded_tables')}, joins={len(node_state.get('join_conditions', []))}")
                                elif "context" in node:
                                    logger.info(f"[CONTEXT] decision={node_state.get('context_decision')}, assembled_len={len(node_state.get('assembled_context', ''))}")
                                elif "validator" in node:
                                    logger.info(f"[VALIDATOR] passed={node_state.get('validation_passed')}, errors={len(node_state.get('validation_errors', []))}, sql_len={len(node_state.get('generated_sql', ''))}")
                                elif "phase5" in node or "sql_gen" in node:
                                    sql = node_state.get("generated_sql", "")
                                    logger.info(f"[SQL_GENERATED] len={len(sql)}, first_150={sql[:150] if sql else 'NONE'}")

                            elif name in _EXPLORER_PASSTHROUGH_EVENTS:
                                yield _sse({"type": name, **payload})

                            elif "clarification" in name or "interrupt" in name:
                                yield _sse({
                                    "type": "clarification_request",
                                    "question": payload.get("question", "Could you clarify your question?"),
                                    "source": payload.get("source", ""),
                                    "session_id": dashboard_session_id,
                                    **{k: v for k, v in payload.items() if k not in ("question", "source")},
                                })

                except Exception as graph_err:
                    logger.error(f"graph_error: {type(graph_err).__name__}: {graph_err}", exc_info=True)
                    yield _terminal_sse(
                        "SQL_GENERATION_FAILED",
                        "Graph execution failed. Please try again.",
                    )
                    return

                logger.info(
                    "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] GRAPH_STREAM_END — "
                    "event_count=%d",
                    1300, event_count,
                )

                # ── 11. CHECK FOR INTERRUPT ─────────────────────────────────────────
                snapshot = graph.get_state(config)
                interrupt_payload = None
                for task in (getattr(snapshot, "tasks", None) or []):
                    for intr in (getattr(task, "interrupts", None) or []):
                        interrupt_payload = getattr(intr, "value", None) or intr
                        break
                    if interrupt_payload:
                        break

                if interrupt_payload:
                    # Issue #5 fix: Persist widget context on interrupt for resume
                    if widget_target_id or is_modification:
                        try:
                            import json as _json
                            await db.execute(
                                update(DashboardChatSession)
                                .where(DashboardChatSession.id == dashboard_session_id)
                                .values({
                                    "focus_widget_id": widget_target_id,
                                    "pending_graph_context": _json.dumps({
                                        "widget_target_id": widget_target_id,
                                        "is_dashboard_modification": is_modification,
                                        "prior_sql": prior_sql,
                                        "is_creation_intent": is_creation_intent,
                                    }),
                                })
                            )
                            await db.commit()
                            logger.info(
                                "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] persisted_widget_context_on_interrupt: "
                                "widget_id=%s is_mod=%s",
                                1366, widget_target_id, is_modification,
                            )
                        except Exception as ctx_err:
                            logger.warning(
                                "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] failed_to_persist_widget_context: %s",
                                1367, ctx_err,
                            )

                    p = interrupt_payload if isinstance(interrupt_payload, dict) else {"raw": str(interrupt_payload)}
                    logger.info(f"interrupt_detected: type={p.get('type', 'unknown')}")
                    yield _sse({
                        "type": "interrupt_request",
                        "is_final": True,
                        "terminal_status": "NEEDS_CLARIFICATION",
                        "question": p.get("question", "Could you clarify?"),
                        "interrupt_type": p.get("type", "clarification"),
                        "source": p.get("source", ""),
                        "session_id": dashboard_session_id,
                        "payload": {**p, "session_id": dashboard_session_id},
                    })
                    return

                final_values = getattr(snapshot, "values", {}) or {}

            # ── 12. POST-GRAPH: READ STATE ────────────────────────────────────
            catalog_pre_executed_rows: Optional[list] = None
            catalog_had_query_result = False
            if catalog_path_values is not None:
                raw_rows = final_values.get("query_result")
                if isinstance(raw_rows, list):
                    catalog_had_query_result = True
                    catalog_pre_executed_rows = raw_rows
            final_response = (final_values.get("final_response") or "").strip()

            logger.info(
                "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] POST_GRAPH — "
                "final_response=%s generated_sql_len=%d validation_passed=%s "
                "replan_count=%d follow_up=%s",
                1335, bool(final_response),
                len(final_values.get("generated_sql", "") or ""),
                final_values.get("validation_passed", False),
                final_values.get("replan_count", 0),
                final_values.get("follow_up_type"),
            )

            # Non-data inline answer (graph mini_explainer or catalog turn_router).
            if final_response and not (final_values.get("generated_sql") or "").strip():
                if is_assist_schema_snapshot_blocked(
                    final_response,
                    grounding_failure=final_values.get("grounding_failure"),
                    schema_explorer_blocked=bool(
                        final_values.get("schema_explorer_blocked")
                    ),
                ):
                    yield _terminal_sse("SCHEMA_UNAVAILABLE", final_response)
                    return

                widget_data_intent = (
                    is_modification or is_creation_intent or has_modify_action
                )
                if _is_mongo_assist_payload(final_values):
                    yield _terminal_sse(
                        "SQL_GENERATION_FAILED" if widget_data_intent else "SUCCESS",
                        final_response,
                    )
                    return
                if widget_data_intent:
                    yield _terminal_sse(
                        "SQL_GENERATION_FAILED",
                        "Could not generate chart SQL for that request. Please try rephrasing.",
                    )
                    return
                logger.info(
                    "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] POST_GRAPH_FINAL_RESPONSE — "
                    "len=%d preview=%r",
                    1341, len(final_response), final_response[:200],
                )
                grounding_failure = final_values.get("grounding_failure") or {}
                failure_code = str(grounding_failure.get("code") or "")
                terminal_status = (
                    "SCHEMA_UNAVAILABLE"
                    if failure_code == "SCHEMA_CATALOG_UNAVAILABLE"
                    else "GROUNDING_FAILED"
                    if grounding_failure
                    else "SUCCESS"
                )
                yield _terminal_sse(terminal_status, final_response)
                return

            generated_sql = (final_values.get("generated_sql") or "").strip()
            graph_sql_source = final_values.get("sql_source")

            validation_passed = final_values.get("validation_passed", False)
            validation_errors = final_values.get("validation_errors") or []
            early_sql = final_values.get("early_sql")
            replan_count = final_values.get("replan_count", 0)
            follow_up = final_values.get("follow_up_type")
            intent_class = final_values.get("intent_classification", {})

            # Fix for Issue #1/#2: If sql_modifier ran with follow_up=extend/refine,
            # treat as modification even if initial is_modification was False
            if follow_up in ("extend", "refine") and focus_widget_id:
                # Reload prior_sql from widget if not already loaded
                if not prior_sql:
                    widget_result = await db.execute(
                        select(DashboardWidget).options(selectinload(DashboardWidget.chart))
                        .where(DashboardWidget.id == focus_widget_id)
                    )
                    mod_widget = widget_result.scalar_one_or_none()
                    if mod_widget and mod_widget.chart and mod_widget.chart.sql_query:
                        prior_sql = mod_widget.chart.sql_query
                if prior_sql:
                    is_modification = True

            logger.info(
                "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] POST_GRAPH_DETAIL — "
                "sql_len=%d validation_passed=%s validation_errors=%d "
                "replan_count=%d follow_up=%s "
                "is_data=%s is_conv=%s",
                1357, len(generated_sql), validation_passed, len(validation_errors),
                replan_count, follow_up,
                intent_class.get('is_data_query'), intent_class.get('is_conversational'),
            )

            if generated_sql:
                logger.info(f"[DASHBOARD_AI] SQL_OUTPUT:\n{generated_sql}")
            if early_sql:
                logger.info(f"[DASHBOARD_AI] EARLY_SQL:\n{early_sql}")
            if validation_errors:
                logger.warning(f"[DASHBOARD_AI] VALIDATION_ERRORS:\n" + "\n".join(f"  - {e}" for e in validation_errors))

            if not generated_sql or not validation_passed:
                logger.info(
                    "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] POST_GRAPH_FAIL — "
                    "reason=%s",
                    1367,
                    "no_sql" if not generated_sql else "validation_failed",
                )
                grounding_failure = final_values.get("grounding_failure") or {}
                failure_code = str(grounding_failure.get("code") or "")
                if grounding_failure:
                    error_msg = grounding_failure.get("message") or "Unable to ground this request safely."
                    terminal_status = (
                        "SCHEMA_UNAVAILABLE"
                        if failure_code == "SCHEMA_CATALOG_UNAVAILABLE"
                        else "GROUNDING_FAILED"
                    )
                elif validation_errors:
                    error_msg = "Unable to create chart. Please try rewording your request."
                    terminal_status = "SQL_GENERATION_FAILED"
                else:
                    error_msg = "Unable to generate a chart from your request. Please try rephrasing it."
                    terminal_status = "SQL_GENERATION_FAILED"
                logger.error(f"CHART_CREATION_FAILED: validation_passed={validation_passed}, errors={len(validation_errors)}")
                yield _terminal_sse(terminal_status, error_msg)
                return

            # ── 13. EXECUTE SQL ────────────────────────────────────────────────
            mongo_collection_hint = str(final_values.get("mongo_collection") or "").strip()
            blocked = (
                []
                if mongo_assist_connection
                else find_blocked_tables_in_sql(generated_sql, deprecated_tables)
            )
            if blocked:
                logger.warning(
                    "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] BLOCKED_TABLES — %s",
                    1380, blocked,
                )
                yield _terminal_sse(
                    "SQL_GENERATION_FAILED",
                    _deprecated_tables_block_message(blocked),
                )
                return

            connection_type = str(getattr(connection, "type", "") or "").lower()
            clean_sql = (
                generated_sql
                if mongo_assist_connection
                else _dashboard_prepare_sql_for_exec(
                    generated_sql,
                    connection_type,
                )
            )

            logger.info(
                "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] SQL_EXEC — "
                "connection_type=%s clean_sql_len=%d sql_preview=%r",
                1394, connection_type, len(clean_sql), clean_sql[:200],
            )
            modify_widget_id = widget_target_id or focus_widget_id
            zero_row_modify_ok = False
            prior_cols: list[str] = []
            prior_chart_payload: dict[str, Any] = {}
            try:
                data: list[dict[str, Any]] = []
                if (
                    catalog_path_values is not None
                    and catalog_had_query_result
                    and catalog_pre_executed_rows
                ):
                    data = list(catalog_pre_executed_rows)
                    logger.info(
                        "[DASHBOARD_AI] using catalog-direct pre-executed rows=%d",
                        len(data),
                    )
                if not data:
                    workflow_user = await _bound_stream_user()
                    try:
                        data, clean_sql = await _dashboard_execute_widget_sql(
                            db=db,
                            workflow_user=workflow_user,
                            connection=connection,
                            schema_to_use=schema_to_use,
                            generated_sql=generated_sql,
                            connection_type=connection_type,
                            workflow_name="dashboard_ai_assistant.add_widget",
                            mongo_collection=mongo_collection_hint or None,
                        )
                        generated_sql = clean_sql
                    except Exception as graph_exec_err:
                        exec_recovered = False
                        err_text = str(graph_exec_err)
                        if (
                            is_modification
                            and (prior_sql or "").strip()
                            and "unknown column" in err_text.lower()
                        ):
                            repaired_sql = await _dashboard_repair_widget_sql(
                                failed_sql=generated_sql,
                                prior_sql=prior_sql,
                                user_query=req_body.prompt,
                                column_context=modifier_column_context,
                                connection_type=connection_type,
                                exec_error=err_text,
                            )
                            if repaired_sql:
                                try:
                                    data, clean_sql = await _dashboard_execute_widget_sql(
                                        db=db,
                                        workflow_user=workflow_user,
                                        connection=connection,
                                        schema_to_use=schema_to_use,
                                        generated_sql=repaired_sql,
                                        connection_type=connection_type,
                                        workflow_name="dashboard_ai_assistant.add_widget",
                                        mongo_collection=mongo_collection_hint or None,
                                    )
                                    generated_sql = clean_sql
                                    exec_recovered = True
                                except Exception as repair_exc:
                                    graph_exec_err = repair_exc
                                    err_text = str(repair_exc)

                        if (
                            not exec_recovered
                            and is_modification
                            and (prior_sql or "").strip()
                        ):
                            recovery = await _dashboard_try_catalog_sql(
                                db=db,
                                connection=connection,
                                company_code=dash_company_code,
                                query=(
                                    f"{req_body.prompt.strip()}\n\n"
                                    f"Apply this change to the existing widget SQL.\n"
                                    f"Prior SQL:\n{prior_sql.strip()}"
                                ),
                                prior_sql=prior_sql,
                                effective_tables=dashboard_full_schema or cached_table_names,
                                chat_history=chat_history,
                                user_name=dash_user_name,
                                user_tz=user_tz_hdr,
                                user_localtime=user_localtime_hdr,
                            )
                            if recovery and (recovery.get("generated_sql") or "").strip():
                                rec_sql = (recovery.get("generated_sql") or "").strip()
                                rec_rows = list(recovery.get("query_result") or [])
                                if rec_rows:
                                    data = rec_rows
                                    generated_sql = rec_sql
                                    clean_sql = (
                                        rec_sql
                                        if mongo_assist_connection
                                        else _dashboard_prepare_sql_for_exec(
                                            rec_sql, connection_type,
                                        )
                                    )
                                else:
                                    rec_mongo_col = str(
                                        recovery.get("mongo_collection") or mongo_collection_hint or ""
                                    ).strip()
                                    data, clean_sql = await _dashboard_execute_widget_sql(
                                        db=db,
                                        workflow_user=workflow_user,
                                        connection=connection,
                                        schema_to_use=schema_to_use,
                                        generated_sql=rec_sql,
                                        connection_type=connection_type,
                                        workflow_name="dashboard_ai_assistant.add_widget",
                                        mongo_collection=rec_mongo_col or None,
                                    )
                                    generated_sql = clean_sql
                                    exec_recovered = True
                            else:
                                if not exec_recovered:
                                    raise graph_exec_err
                        elif not exec_recovered:
                            raise graph_exec_err
                logger.info(
                    "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] SQL_RESULT — "
                    "rows=%d columns=%s",
                    1400, len(data) if data else 0,
                    list(data[0].keys()) if data else [],
                )
            except TresProxyError as proxy_err:
                logger.error(f"[DASHBOARD_AI] PROXY_ERROR: {proxy_err.user_message}")
                yield _terminal_sse(
                    "SQL_EXECUTION_FAILED",
                    proxy_err.user_message or "Database query failed.",
                )
                return
            except Exception as exec_err:
                logger.error(
                    f"[DASHBOARD_AI] SQL_EXEC_ERROR: {type(exec_err).__name__}: {exec_err}",
                    exc_info=True,
                )
                yield _terminal_sse(
                    "SQL_EXECUTION_FAILED",
                    _dashboard_safe_exec_error_message(exec_err),
                )
                return

            if not data:
                if is_modification and modify_widget_id:
                    prior_cols, prior_chart_payload = await _prior_chart_layout_from_widget(
                        db, int(modify_widget_id),
                    )
                    if prior_cols or prior_chart_payload:
                        zero_row_modify_ok = True
                        logger.warning(
                            "[DASHBOARD_AI] modification returned 0 rows; "
                            "updating widget SQL anyway widget_id=%s",
                            modify_widget_id,
                        )
                    else:
                        logger.info(
                            "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] NO_DATA — "
                            "SQL returned 0 rows, returning friendly message",
                            1452,
                        )
                        friendly_msg = (
                            "No data found for your request. "
                            "Try adjusting your filters or date range."
                        )
                        yield _terminal_sse("NO_DATA", friendly_msg)
                        return
                else:
                    logger.info(
                        "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] NO_DATA — "
                        "SQL returned 0 rows, returning friendly message",
                        1452,
                    )
                    friendly_msg = (
                        "No data found for your request. "
                        "Try adjusting your filters or date range."
                    )
                    yield _terminal_sse("NO_DATA", friendly_msg)
                    return

            # ── 14. CHART SUGGESTION + WIDGET CREATION ─────────────────────────
            if zero_row_modify_ok:
                columns = prior_cols or []
                cleaned_data: list[dict[str, Any]] = []
                suggestion = {
                    "plot_type": prior_chart_payload.get("type") or "line",
                    "x_axis": prior_chart_payload.get("x_axis"),
                    "y_axis": prior_chart_payload.get("y_axis"),
                    "title": None,
                }
            else:
                columns = list(data[0].keys())
                cleaned_data = beautify_scalar_chart_rows(
                    convert_decimals_for_json(data),
                    columns,
                )
                try:
                    suggestion, _ = await get_chart_suggestion(
                        get_llm(),
                        req_body.prompt,
                        columns,
                        row_count=len(data),
                        sample_row=cleaned_data[0] if cleaned_data else None,
                    )
                    if not suggestion:
                        suggestion = get_fallback_chart_suggestion(columns)
                except Exception as sugg_err:
                    logger.error(
                        f"[DASHBOARD_AI] CHART_SUGGEST_ERROR: {type(sugg_err).__name__}: {sugg_err}",
                    )
                    suggestion = get_fallback_chart_suggestion(columns)

            chart_type = suggestion.get("plot_type") or "chart"
            x_axis = suggestion.get("x_axis")
            y_axis = suggestion.get("y_axis")
            logger.info(
                "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] CHART_SUGGEST — "
                "type=%s x_axis=%s y_axis=%s",
                1479, chart_type, x_axis, y_axis,
            )

            chart_data_payload = finish_metric_chart_payload(
                {
                    "type": chart_type,
                    "x_axis": x_axis,
                    "y_axis": y_axis,
                    "x_axis_label": humanize_column(x_axis) if x_axis else None,
                    "y_axis_label": humanize_column(y_axis) if y_axis else None,
                    "data": cleaned_data,
                    "column_labels": {c: humanize_column(c) for c in columns},
                },
                sample_row=cleaned_data[0] if cleaned_data else None,
            )

            # ── 15. GENERATE TITLE ────────────────────────────────────────────────
            result = await db.execute(select(DashboardWidget).where(DashboardWidget.dashboard_id == dashboard_id))
            existing_widgets = result.scalars().all()

            old_title = None
            if is_modification and focus_widget_id:
                old_widget = next((w for w in existing_widgets if w.id == focus_widget_id), None)
                if old_widget:
                    old_title = old_widget.title

            logger.info(
                "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] TITLE_GEN — "
                "is_modification=%s focus_widget=%s old_title=%s existing_count=%d",
                1498, is_modification, focus_widget_id, old_title, len(existing_widgets),
            )

            try:
                if is_modification and old_title:
                    # For modifications, generate updated title reflecting change
                    new_title = await _generate_title_for_modification(
                        user_prompt=req_body.prompt,
                        old_title=old_title,
                        columns=columns,
                        sql_query=clean_sql,
                    )
                    logger.info(f"title_updated: old='{old_title}' → new='{new_title}'")
                else:
                    # For new widgets, generate fresh title
                    new_title = suggestion.get("title") or await generate_chart_title(get_llm(), req_body.prompt, columns)
                    logger.info(f"title_generated: new='{new_title}'")
            except Exception as title_err:
                logger.error(f"title_gen_error: {title_err}")
                new_title = old_title or (f"Chart - {columns[0]}" if columns else "Chart")

            try:
                placement = await suggest_widget_placement(
                    existing_widgets=list(existing_widgets), chart_type=chart_type,
                    title=new_title, canvas_layout=getattr(req_body, "canvas_layout", None),
                    data_point_count=len(cleaned_data) if isinstance(cleaned_data, list) else None,
                )
            except Exception as place_err:
                logger.error(f"[DASHBOARD_AI] PLACEMENT_ERROR: {type(place_err).__name__}: {place_err}")
                placement = {"x": 0, "y": 0, "w": 4, "h": 2}
            logger.info(
                "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] PLACEMENT — x=%s y=%s w=%s h=%s",
                1539, placement.get("x"), placement.get("y"), placement.get("w"), placement.get("h"),
            )

            try:
                available_filters = await generate_filters_for_chart(columns, cleaned_data, clean_sql)
            except Exception as filter_err:
                logger.error(f"[DASHBOARD_AI] FILTER_ERROR: {type(filter_err).__name__}: {filter_err}")
                available_filters = []
            logger.info(
                "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] FILTERS — count=%d",
                1545, len(available_filters),
            )

            widget_config = {
                "x_axis": x_axis, "y_axis": y_axis,
                "x_axis_label": humanize_column(x_axis) if x_axis else None,
                "y_axis_label": humanize_column(y_axis) if y_axis else None,
                "column_labels": {c: humanize_column(c) for c in columns},
                "sql_query": clean_sql,
                "available_filters": available_filters,
                "active_filters": {},
            }

            new_chart = Chart(
                user_id=dash_user_id, connection_id=connection.id,
                prompt=req_body.prompt, chart_type=chart_type,
                chart_data=json.dumps(chart_data_payload), title=new_title,
                sql_query=clean_sql,
            )
            db.add(new_chart)
            await db.flush()

            action = "added"
            new_widget = None
            if is_modification and modify_widget_id:
                # Check if widget exists in existing_widgets
                target_widget = next((w for w in existing_widgets if w.id == modify_widget_id), None)
                if target_widget:
                    # Use direct SQL update to avoid greenlet issues
                    # Update BOTH chart_id AND title for modifications
                    await db.execute(
                        update(DashboardWidget)
                        .where(DashboardWidget.id == modify_widget_id)
                        .values(
                            chart_id=new_chart.id,
                            title=new_title,
                            widget_config=json.dumps(widget_config),
                        )
                    )
                    action = "modified"
                    # Fetch the updated widget for later use
                    result = await db.execute(
                        select(DashboardWidget).where(DashboardWidget.id == modify_widget_id)
                    )
                    new_widget = result.scalar_one_or_none()
                else:
                    logger.error(f"Modification requested for widget {modify_widget_id} but not found")
                    yield _terminal_sse(
                        "CANCELLED",
                        f"Widget {modify_widget_id} not found. Please select another widget to modify.",
                    )
                    return
            else:
                new_widget = DashboardWidget(
                    dashboard_id=dashboard_id, chart_id=new_chart.id,
                    widget_type="chart", title=new_title,
                    position_x=float(placement["x"]), position_y=float(placement["y"]),
                    width=float(placement["w"]), height=float(placement["h"]),
                    widget_config=json.dumps(widget_config),
                )
                db.add(new_widget)

            await db.commit()
            await db.refresh(new_widget)
            logger.info(
                "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] WIDGET_%s — "
                "widget_id=%d title=%r chart_id=%d sql_len=%d action=%s",
                1615, action.upper(), new_widget.id, new_title, new_chart.id,
                len(clean_sql), action,
            )

            try:
                log_user = await _bound_stream_user()
                await create_dashboard_log(
                    db, dashboard, log_user,
                    action=f"widget_{action}",
                    action_label=f"{dash_username or dash_user_name} {action} widget \"{new_title}\" using prompt \"{req_body.prompt}\"",
                    triggered_by="ai", prompt=req_body.prompt,
                    after_state={"title": new_title, "widget_type": "chart"},
                )
                await db.commit()
            except Exception as log_err:
                logger.error(f"dashboard_log_error: {type(log_err).__name__}: {log_err}")
                await db.rollback()

            result = await db.execute(
                select(Dashboard).options(selectinload(Dashboard.widgets).selectinload(DashboardWidget.chart))
                .where(Dashboard.id == dashboard_id)
            )
            updated_dashboard = result.scalar_one_or_none()
            full_response = convert_dashboard_to_response(updated_dashboard)
            widget_data = next((w for w in full_response.widgets if w.id == new_widget.id), None)

            # Issue #1 fix: Guard against null widget_data after response conversion
            if not widget_data:
                logger.warning(f"[DASHBOARD_AI] widget_created_but_not_in_response: id={new_widget.id}, fetching from db")
                result = await db.execute(select(DashboardWidget).where(DashboardWidget.id == new_widget.id))
                widget_db = result.scalar_one_or_none()
                if widget_db:
                    from services.schema import convert_dashboard_widget_to_response
                    widget_data = convert_dashboard_widget_to_response(widget_db)

            response_type = "widget_update" if action == "modified" else "widget_add"
            summary = await _generate_friendly_summary(
                action=action,
                chart_type=chart_type,
                title=new_title,
                row_count=len(cleaned_data),
                columns=columns,
                prompt=req_body.prompt,
            )
            if zero_row_modify_ok:
                summary = (
                    "I updated the chart SQL for your request, but the query returned no rows. "
                    "The widget was saved with the new query — try refreshing the dashboard or "
                    "broadening filters.\n\n"
                    f"{summary}"
                )

            db.add(DashboardChatMessage(
                session_id=dashboard_session_id, dashboard_id=dashboard_id,
                message_type="assistant", content=summary,
            ))
            # Batch focus_widget_id + pending_alert_config clear into single update
            try:
                await db.execute(
                    update(DashboardChatSession)
                    .where(DashboardChatSession.id == dashboard_session_id)
                    .values({
                        "focus_widget_id": new_widget.id,
                        "pending_alert_config": None
                    })
                )
                await db.commit()
                logger.info(
                    "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] cleared_pending_widget_context and updated focus",
                    1785,
                )
            except Exception as update_err:
                logger.warning(
                    "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] failed_to_update_session: %s",
                    1786, update_err,
                )

            logger.info(
                "[DASHBOARD_AI] [routers/dashboard_ai.py:%d] FLOW_COMPLETE — "
                "response_type=%s widget_id=%s action=%s",
                1665, response_type, new_widget.id, action,
            )

            final_payload = DashboardChatResponse(
                response_type=response_type, content=summary,
                widget_id=new_widget.id, widget_data=widget_data,
            ).model_dump(mode="json")
            final_payload["terminal_status"] = "SUCCESS"
            yield _sse({
                "type": "final",
                "step": 1,
                "is_final": True,
                "terminal_status": "SUCCESS",
                "payload": final_payload,
            })

        except HTTPException:
            raise
        except MavenDBAccessRestrictedError:
            yield format_maven_db_restricted_sse_event()
        except Exception as exc:
            restricted = resolve_maven_db_restriction(exc)
            if restricted is not None:
                yield format_maven_db_restricted_sse_event()
                return
            logger.error("[dashboard_ai] Fatal error: %s", exc, exc_info=True)
            try:
                await db.rollback()
            except Exception:
                pass
            yield _terminal_sse("SQL_GENERATION_FAILED", _safe_exception_message(exc))

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


async def _resolve_dashboard_widget_via_llm(
    prompt: str,
    all_widgets: list,
    current_focus_id: Optional[int],
    llm: Any,
) -> Optional[int]:
    """Ask the LLM if the user is referring to an existing widget by name.
    Returns the widget ID if a match is found, or None (use current focus)."""
    prompt_lower = prompt.lower().strip()

    # If query starts with creation indicators, it's definitely NOT a modification
    creation_starts = ("create", "add ", "new widget", "new chart", "new graph")
    if any(prompt_lower.startswith(s) for s in creation_starts):
        return None

    # Only attempt if query might reference a widget or has modification language
    has_widget_ref = any(kw in prompt_lower for kw in ["widget", "chart", "graph"])
    has_modify_action = any(w in prompt_lower for w in ["update", "change", "modify", "edit", "same"])

    if not has_widget_ref and not has_modify_action:
        return None

    if not all_widgets:
        return None

    titles = [{"id": w.id, "title": w.title} for w in all_widgets]
    focus_name = ""
    if current_focus_id:
        w = next((w for w in all_widgets if w.id == current_focus_id), None)
        if w:
            focus_name = w.title

    ctx = f"Available widgets: {json.dumps(titles)}"
    if focus_name:
        ctx += f"\nCurrently focused widget: \"{focus_name}\" (ID: {current_focus_id})"

    sys_msg = (
        "You are a widget resolver for a BI dashboard. "
        "Given the user's request and the list of available widgets, "
        "determine which widget the user is referring to."
    )
    user_msg = (
        f"{ctx}\n\nUser request: \"{prompt}\"\n\n"
        "Key rule: If the user says 'create', 'add', 'new', or describes something "
        "that does not match any existing widget's topic, they want a NEW widget — return 0.\n"
        "If the user explicitly references an existing widget by its title or topic, "
        "return that widget's ID.\n"
        "If they refer to the currently focused widget without naming a specific different one, return 0.\n"
        "Only respond with the number."
    )

    try:
        response = await llm.ainvoke([
            {"role": "system", "content": sys_msg},
            {"role": "user", "content": user_msg},
        ])
        raw = (response.content or "").strip()
        wid = int(raw)
        if wid > 0 and any(w.id == wid for w in all_widgets):
            logger.info(f"widget_resolved: id={wid}")
            return wid
    except (ValueError, TypeError, AttributeError) as e:
        logger.debug(f"widget_resolution_failed: {type(e).__name__}: {e}")

    return None


def _safe_exception_message(error: Exception) -> str:
    try:
        return str(error) or "An unexpected error occurred."
    except Exception:
        return "An unexpected error occurred."
