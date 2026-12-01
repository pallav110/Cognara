"""
NL→SQL background pipeline stage handlers for pipeline_key="nl_sql".

Stage sequence: plan → execute → validate → memory → notify

plan    — loads all context, runs the full LangGraph graph (SIMPLE path,
          sql_only=True so interrupts are never triggered), returns result.
execute — extracts and surfaces the SQL + final_response from the plan result.
validate— checks that a usable response was produced.
memory  — persists the conversation turn to the ChatSession DB table.
notify  — publishes the result via Redis pub/sub for client delivery.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select

from config.database import db_manager
from models import AgentRun, AgentStep, Connection, User
from services.cache import redis_manager
from services.task_service import parse_json

logger = logging.getLogger("agent_stages.nl_sql_pipeline")


def _utc_now_str() -> str:
    return datetime.now(timezone.utc).isoformat()


def _user_time_context() -> str:
    return f"User local time: {_utc_now_str()} (UTC, UTC+00:00)"


def _build_prompt_context_block(resolution: dict) -> str:
    """Reconstruct the INDUSTRY → COMPANY → USER prompt hierarchy block."""
    def _norm(v) -> str:
        return str(v).strip() if v else ""

    def _layer(name: str, general, technical) -> str:
        g, t = _norm(general), _norm(technical)
        if not g and not t:
            return ""
        lines = [f"{name} PROMPT CONTEXT:"]
        if g:
            lines.append(f"- General: {g}")
        if t:
            lines.append(f"- Technical: {t}")
        return "\n".join(lines)

    category = resolution.get("category")
    company_config = resolution.get("company_config")
    user_preference = resolution.get("user_preference")

    layers = [
        _layer(
            "INDUSTRY",
            getattr(category, "general_prompt", None),
            getattr(category, "technical_prompt", None),
        ),
        _layer(
            "COMPANY",
            getattr(company_config, "general_prompt", None)
            or getattr(company_config, "prompt", None),
            getattr(company_config, "technical_prompt", None),
        ),
        _layer(
            "USER",
            getattr(user_preference, "general_prompt", None),
            getattr(user_preference, "technical_prompt", None),
        ),
    ]
    resolved = [b for b in layers if b]
    if not resolved:
        return ""
    return (
        "PROMPT HIERARCHY (precedence: USER overrides COMPANY overrides INDUSTRY"
        " when they conflict):\n" + "\n\n".join(resolved)
    )


def _build_initial_state(
    *,
    query: str,
    connection_id: int,
    user_id: int,
    user_name: str,
    company_code: str,
    db_type: str,
    sql_dialect: str,
    effective_tables: list,
    feedback_rules: list,
    recent_messages: list,
    conversation_summary: str,
    db_session_id: int,
    prompt_context_block: str,
) -> dict:
    return {
        "query": query,
        "connection_id": str(connection_id),
        "user_id": str(user_id),
        "user_name": user_name,
        "company_code": company_code,
        "db_type": db_type,
        "chat_history": recent_messages,
        "db_session_id": db_session_id,
        "user_time_context": _user_time_context(),
        "available_tables": effective_tables,
        "sql_only": True,
        "bypass_interrupts": True,
        "feedback_rules": feedback_rules,
        "replan_count": 0,
        "sql_retry_count": 0,
        "reflection_count": 0,
        "planner_clarification_count": 0,
    }


async def handle_plan(run: AgentRun, step: AgentStep) -> dict:
    """
    Context loading + full LangGraph graph execution on the SIMPLE path.

    This is the heavyweight stage. All subsequent stages are lightweight
    post-processing of the result produced here.
    """
    if not run.prompt:
        return {"stage": "plan", "skipped": True, "error": "No prompt provided"}

    if not run.connection_id:
        return {
            "stage": "plan",
            "skipped": True,
            "error": "nl_sql pipeline requires a connection_id",
        }

    async with db_manager.SessionLocal() as db:
        user_result = await db.execute(select(User).where(User.id == run.user_id))
        user = user_result.scalar_one_or_none()
        if not user:
            return {
                "stage": "plan",
                "skipped": True,
                "error": f"User {run.user_id} not found",
            }

        conn_result = await db.execute(
            select(Connection).where(
                Connection.id == run.connection_id,
                Connection.is_deleted == 0,
            )
        )
        connection = conn_result.scalar_one_or_none()
        if not connection:
            return {
                "stage": "plan",
                "skipped": True,
                "error": f"Connection {run.connection_id} not found or inactive",
            }

        if str(run.company_code or "") != str(user.company_id or ""):
            return {"stage": "plan", "scope_error": True, "error": "Run company does not match the user"}

        raw_session_id: Optional[int] = None
        if run.source_type == "chat_session" and run.source_id:
            try:
                raw_session_id = int(run.source_id)
            except (ValueError, TypeError):
                raw_session_id = None

        from nlsql.agent_core.memory import ensure_session, load_context, persist_user_turn
        chat_session = await ensure_session(
            user_id=user.id,
            company_code=str(user.company_id or ""),
            connection=connection,
            session_id=raw_session_id,
            db=db,
            request_id=str(run.id),
        )
        db_session_id = chat_session.id

        from services.agent_connection_utils import ensure_connection_pool_and_langchain_db
        langchain_db, err = await ensure_connection_pool_and_langchain_db(
            connection, db=db, user=user
        )
        if err:
            return {"stage": "plan", "connection_error": True, "error": err}

        sql_dialect: str = getattr(langchain_db, "dialect", connection.type or "mysql").lower()
        db_type: str = (connection.type or "mysql").lower()

        from nlsql.agent_core.tools import register_langchain_db
        from services.schema_cache import get_cached_table_names
        from services.feedback_rules import get_relevant_rules

        raw_tables = await get_cached_table_names(connection.id, langchain_db, user.id)
        effective_tables = list(raw_tables)
        register_langchain_db(connection.id, langchain_db)

        feedback_rules = await get_relevant_rules(
            run.prompt, run.company_code, connection.id, db=db
        )

        recent_messages, conversation_summary = await load_context(
            db_session_id, db, max_recent=10
        )
        await persist_user_turn(db_session_id, run.prompt, run.connection_id, db)

        # Resolve INDUSTRY → COMPANY → USER prompt hierarchy
        prompt_context_block = ""
        try:
            from services.persona_service import resolve_persona_runtime
            resolution = await resolve_persona_runtime(
                db, company_code=run.company_code, user_id=user.id
            )
            prompt_context_block = _build_prompt_context_block(resolution)
        except Exception as exc:
            logger.warning("handle_plan: persona resolution failed: %s", exc)

    user_name = (user.name or user.username or "").strip()

    initial_state = _build_initial_state(
        query=run.prompt,
        connection_id=run.connection_id,
        user_id=user.id,
        user_name=user_name,
        company_code=run.company_code,
        db_type=db_type,
        sql_dialect=sql_dialect,
        effective_tables=effective_tables,
        feedback_rules=feedback_rules,
        recent_messages=recent_messages,
        conversation_summary=conversation_summary,
        db_session_id=db_session_id,
        prompt_context_block=prompt_context_block,
    )

    # Fresh graph per run
    from nlsql.graph import get_graph
    graph = get_graph()
    config = {"configurable": {"thread_id": f"bg-agent:{run.id}"}}

    try:
        final_state = await graph.ainvoke(initial_state, config)
    except Exception as exc:
        logger.exception(
            "handle_plan: graph execution failed run=%s error=%s", run.id, exc
        )
        return {
            "stage": "plan",
            "graph_error": True,
            "error": str(exc),
            "db_session_id": db_session_id,
        }

    return {
        "stage": "plan",
        "plan_completed": True,
        "final_response": final_state.get("final_response", ""),
        "generated_sql": final_state.get("generated_sql", ""),
        "query_result": final_state.get("query_result"),
        "error_message": final_state.get("error_message"),
        "db_session_id": db_session_id,
        "connection_id": run.connection_id,
        "grounded_tables": final_state.get("grounded_tables", []),
    }


async def handle_execute(run: AgentRun, step: AgentStep) -> dict:
    """Extract and surface the SQL result produced in the plan stage."""
    upstream = parse_json(step.input_json, default={}).get("upstream_result", {})

    if upstream.get("skipped") or upstream.get("graph_error") or upstream.get("connection_error"):
        return {
            "stage": "execute",
            "skipped": True,
            "error": upstream.get("error", "Plan stage did not complete successfully"),
        }

    return {
        "stage": "execute",
        "has_result": bool(upstream.get("final_response") or upstream.get("generated_sql")),
        "final_response": upstream.get("final_response", ""),
        "generated_sql": upstream.get("generated_sql", ""),
        "query_result": upstream.get("query_result"),
        "error_message": upstream.get("error_message"),
        "db_session_id": upstream.get("db_session_id"),
        "connection_id": upstream.get("connection_id"),
        "grounded_tables": upstream.get("grounded_tables", []),
    }


async def handle_validate(run: AgentRun, step: AgentStep) -> dict:
    """Validate that the pipeline produced a usable response."""
    upstream = parse_json(step.input_json, default={}).get("upstream_result", {})

    if upstream.get("skipped"):
        return {
            "stage": "validate",
            "passed": False,
            "skipped": True,
            "issues": [upstream.get("error", "Upstream stage was skipped")],
        }

    issues = []
    final_response = upstream.get("final_response", "")
    error_message = upstream.get("error_message")

    if not final_response or not final_response.strip():
        issues.append("Pipeline produced no final_response")
    if error_message:
        issues.append(f"Pipeline error: {error_message}")

    return {
        "stage": "validate",
        "passed": len(issues) == 0,
        "issues": issues,
        "final_response": final_response,
        "generated_sql": upstream.get("generated_sql", ""),
        "query_result": upstream.get("query_result"),
        "db_session_id": upstream.get("db_session_id"),
        "connection_id": upstream.get("connection_id"),
    }


async def handle_memory(run: AgentRun, step: AgentStep) -> dict:
    """Persist the assistant's response to the ChatSession DB."""
    upstream = parse_json(step.input_json, default={}).get("upstream_result", {})

    final_response = upstream.get("final_response", "")
    generated_sql = upstream.get("generated_sql", "")
    db_session_id = upstream.get("db_session_id")

    if not db_session_id or not final_response:
        return {
            "stage": "memory",
            "persisted": False,
            "reason": "No session ID or response to persist",
            "db_session_id": db_session_id,
        }

    try:
        from nlsql.agent_core.memory import persist_assistant_turn
        async with db_manager.SessionLocal() as db:
            await persist_assistant_turn(
                db_session_id,
                final_response,
                sql_query=generated_sql or None,
                chart_data=None,
                db=db,
            )
    except Exception as exc:
        logger.warning(
            "handle_memory: failed to persist session=%s error=%s", db_session_id, exc
        )
        return {
            "stage": "memory",
            "persisted": False,
            "error": str(exc),
            "db_session_id": db_session_id,
        }

    return {
        "stage": "memory",
        "persisted": True,
        "db_session_id": db_session_id,
        "final_response": final_response,
        "generated_sql": generated_sql,
        "query_result": upstream.get("query_result"),
    }


async def handle_notify(run: AgentRun, step: AgentStep) -> dict:
    """Publish the final result via Redis pub/sub for client delivery."""
    upstream = parse_json(step.input_json, default={}).get("upstream_result", {})

    final_response = upstream.get("final_response", "")
    generated_sql = upstream.get("generated_sql", "")
    query_result = upstream.get("query_result")

    redis_client = redis_manager.redis_client
    notified = False
    if redis_client and final_response:
        try:
            channel = f"agent_run:{run.id}"
            payload = json.dumps(
                {
                    "event": "result",
                    "run_id": run.id,
                    "company_code": run.company_code,
                    "final_response": final_response,
                    "generated_sql": generated_sql,
                    "query_result": query_result,
                    "status": "complete",
                },
                default=str,
            )
            await redis_client.publish(channel, payload)
            notified = True
        except Exception as exc:
            logger.warning("handle_notify: Redis publish failed run=%s: %s", run.id, exc)

    return {
        "stage": "notify",
        "notified": notified,
        "run_id": run.id,
        "final_response": final_response,
    }
