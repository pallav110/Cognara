"""SSE stream for MetaKB catalog-direct SQL chat."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession

from core.connection_pool import connection_pool
from models import Connection
from nlsql.agent_core.memory import persist_assistant_turn
from nlsql.sse_contract import build_complete_event, build_terminal_agent_step
from services.sql_postprocess import postprocess_sql
from simple_nlsql.catalog_resolve import catalog_unavailable_message
from simple_nlsql.sql.catalog_context import (
    build_column_context,
    catalog_table_names_for_guardrails,
    format_catalog_for_prompt,
    select_tables_for_prompt,
)
from simple_nlsql.sql.executor import run_sql_query
from simple_nlsql.sql.guardrails import (
    SqlGuardrailError,
    build_unknown_column_repair_hint,
    validate_sql_plan,
)
from simple_nlsql.catalog_direct.narrate import narrate_analytical_answer
from simple_nlsql.catalog_direct.sse import (
    CatalogProgress,
    catalog_stage,
    stage_message,
    stream_catalog_turn,
)
from simple_nlsql.catalog_direct.turn_context import build_turn_context
from simple_nlsql.catalog_direct.turn_router import (
    is_catalog_non_data_question,
    try_resolve_non_data_turn,
)
from simple_nlsql.sql.planner import plan_sql_query
from simple_nlsql.sql.tracing import get_langsmith_run_id, traceable

_log = logging.getLogger("simple_nlsql.sql.stream")

_CONVERSATIONAL_PHRASES = frozenset(
    {
        "hi",
        "hello",
        "hey",
        "good morning",
        "good afternoon",
        "good evening",
        "how are you",
        "what's up",
        "whats up",
        "thanks",
        "thank you",
        "bye",
        "goodbye",
    }
)
_CONVERSATIONAL_TOKENS = frozenset(
    {
        "hi",
        "hello",
        "hey",
        "there",
        "thanks",
        "thank",
        "you",
        "bye",
        "good",
        "morning",
        "afternoon",
        "evening",
    }
)

_SQL_GREETING_REPLY = (
    "Hello! I'm connected to your database. Ask a question about your data."
)


@dataclass
class _SqlTurnResult:
    text: str
    user_query: str
    sql_query: str = ""
    query_result: list[dict[str, Any]] = field(default_factory=list)
    columns: list[str] | None = None
    langsmith_run_id: str | None = None
    pipeline_summary: dict[str, Any] | None = None


def _is_conversational_query(question: str) -> bool:
    normalized = " ".join(str(question or "").strip().lower().rstrip(".!?,;").split())
    if not normalized:
        return True
    if normalized in _CONVERSATIONAL_PHRASES:
        return True
    words = normalized.split()
    if len(words) <= 4 and all(word in _CONVERSATIONAL_TOKENS for word in words):
        return True
    return False


def _catalog_blocked_message(
    catalog_pins: dict[str, Any],
    connection_type: str | None,
) -> str | None:
    if catalog_pins.get("catalog_source") == "unavailable":
        return str(
            catalog_pins.get("schema_explorer_blocked_message")
            or catalog_pins.get("final_response")
            or catalog_unavailable_message(connection_type)
        )
    return None


def _sql_dialect(connection: Connection) -> str:
    db_type = str(getattr(connection, "type", "") or "mysql").strip().lower()
    return "postgresql" if db_type == "postgresql" else "mysql"


async def _emit_answer(
    *,
    turn: _SqlTurnResult,
    db_session_id: int,
    db: AsyncSession,
) -> AsyncGenerator[str, None]:
    turn_artifact: dict[str, Any] = {"user_query": turn.user_query}
    if turn.langsmith_run_id:
        turn_artifact["langsmith_run_id"] = turn.langsmith_run_id

    message_id = await persist_assistant_turn(
        session_id_int=db_session_id,
        content=turn.text,
        sql_query=turn.sql_query or None,
        chart_data=None,
        db=db,
        turn_artifact=turn_artifact,
    )
    payload: dict[str, Any] = {
        "content": turn.text,
        "response": turn.text,
        "response_type": "answer",
        "sql_query": turn.sql_query,
        "query_result": turn.query_result or [],
        "claim_verification": {},
    }
    if turn.columns is not None:
        payload["columns"] = turn.columns
    if turn.langsmith_run_id:
        payload["langsmith_run_id"] = turn.langsmith_run_id

    yield f"data: {json.dumps({'type': 'token', 'content': turn.text})}\n\n"
    terminal_step = build_terminal_agent_step(
        content=turn.text,
        response_type="answer",
        payload=payload,
        session_id=db_session_id,
        message_id=message_id,
        pipeline_summary=turn.pipeline_summary,
        langsmith_run_id=turn.langsmith_run_id,
    )
    yield f"data: {json.dumps(terminal_step)}\n\n"
    complete_event = build_complete_event(
        session_id=db_session_id,
        message_id=message_id,
        pipeline_summary=turn.pipeline_summary,
        langsmith_run_id=turn.langsmith_run_id,
    )
    yield f"data: {json.dumps(complete_event)}\n\n"


@traceable(name="sql_catalog_chat", run_type="chain")
async def _execute_sql_turn(
    *,
    query: str,
    connection: Connection,
    catalog_snapshot: Any,
    catalog_pins: dict[str, Any],
    chat_history: list[dict[str, Any]] | None,
    effective_tables: list[str] | None = None,
    user_name: str = "",
    user_tz: str | None = None,
    user_localtime: str | None = None,
    progress: CatalogProgress | None,
    prior_sql: str = "",
) -> _SqlTurnResult:
    _stage = lambda node: stage_message("sql", node)
    db_type = _sql_dialect(connection)
    blocked = _catalog_blocked_message(catalog_pins, getattr(connection, "type", None))
    if blocked:
        return _SqlTurnResult(
            text=blocked,
            user_query=query,
            langsmith_run_id=get_langsmith_run_id(),
        )

    if _is_conversational_query(query):
        return _SqlTurnResult(
            text=_SQL_GREETING_REPLY,
            user_query=query,
            langsmith_run_id=get_langsmith_run_id(),
        )

    conn_id = int(connection.id)
    pool_entry = connection_pool.pools.get(conn_id)
    if pool_entry is None:
        return _SqlTurnResult(
            text="Could not connect to the data source. Check connection settings.",
            user_query=query,
            langsmith_run_id=get_langsmith_run_id(),
        )

    available_tables = catalog_table_names_for_guardrails(catalog_snapshot)
    scope_for_prompt = effective_tables or available_tables
    column_context = build_column_context(catalog_snapshot)
    prompt_tables = select_tables_for_prompt(catalog_snapshot, query)
    catalog_text = format_catalog_for_prompt(catalog_snapshot, tables=prompt_tables)
    dialect = db_type

    company_code = str(getattr(connection, "company_code", "") or "")

    async def _understand_turn() -> Any:
        kb_text = ""
        try:
            from simple_nlsql.mongo.kb_context import fetch_mongo_kb_context

            scope_names = scope_for_prompt
            kb_ctx = await fetch_mongo_kb_context(
                question=query,
                company_code=company_code,
                connection_id=conn_id,
                collection_names=sorted({str(t) for t in scope_names if str(t).strip()}) or None,
            )
            kb_text = kb_ctx.text or ""
            if kb_ctx.degraded:
                _log.info(
                    "sql kb context degraded connection=%s reason=%s",
                    conn_id,
                    kb_ctx.reason,
                )
        except Exception as exc:
            _log.warning("sql kb context inject skipped connection=%s: %s", conn_id, exc)

        turn_ctx = build_turn_context(
            question=query,
            connection=connection,
            scope_names=list(scope_for_prompt),
            kb_context_text=kb_text,
            user_name=user_name,
            company_code=company_code,
            user_tz=user_tz,
            user_localtime=user_localtime,
            chat_history=chat_history,
            engine="sql",
        )
        return await try_resolve_non_data_turn(turn_ctx), kb_text

    non_data, kb_text = await catalog_stage(
        progress,
        "mini_explainer",
        _stage("mini_explainer"),
        _understand_turn,
        complete_summary="Ready",
    )
    if non_data is not None and not (prior_sql or "").strip():
        _log.info(
            "sql catalog-direct non-data turn connection=%s kind=%s",
            conn_id,
            non_data.kind,
        )
        return _SqlTurnResult(
            text=non_data.text,
            user_query=query,
            langsmith_run_id=get_langsmith_run_id(),
        )
    if non_data is not None and (prior_sql or "").strip():
        _log.info(
            "sql catalog-direct skipping non-data kind=%s (widget assist prior_sql present)",
            non_data.kind,
        )

    def _execution_user_message(exc: Exception) -> str:
        raw = str(exc).strip()
        lowered = raw.lower()
        if "unknown column" in lowered:
            return (
                "I used a column that is not on that table in the catalog. "
                "Try rephrasing or name the field you mean."
            )
        if "timeout" in lowered:
            return "The query timed out. Try a simpler question or narrower filters."
        if "syntax" in lowered or "parse" in lowered:
            return "The generated SQL was not valid for this database. Try rephrasing."
        if raw and len(raw) < 220 and "api_key" not in lowered:
            return f"The query could not be run. ({raw[:200]})"
        return "The query could not be run. Try a simpler question."

    plan = None
    sql = ""
    repair_context = ""
    if (prior_sql or "").strip():
        repair_context = (
            "The user is refining an existing SQL query for a dashboard widget.\n"
            f"Prior SQL:\n{prior_sql.strip()}\n"
            "Produce updated SQL that applies the user's request."
        )
    columns: list[str] = []
    rows: list[dict[str, Any]] = []

    max_attempts = 3
    for attempt in range(max_attempts):
        try:

            async def _plan_sql() -> Any:
                nonlocal plan
                plan = await plan_sql_query(
                    question=query,
                    catalog_text=catalog_text,
                    dialect=dialect,
                    chat_history=chat_history,
                    kb_context_text=kb_text,
                    repair_context=repair_context,
                )
                return (plan.explanation or "").strip() or "SQL drafted"

            await catalog_stage(
                progress,
                "sql_from_evidence",
                _stage("sql_from_evidence"),
                _plan_sql,
                complete_summary=lambda summary: summary,
            )

            async def _validate_sql() -> str:
                nonlocal sql
                assert plan is not None
                sql = validate_sql_plan(
                    plan.sql,
                    available_tables=available_tables,
                    column_context=column_context,
                    dialect=dialect,
                    authorized_tables=effective_tables or None,
                )
                if dialect == "postgresql":
                    sql = postprocess_sql(sql, column_context=column_context)
                return "SQL validated"

            await catalog_stage(
                progress,
                "validator",
                _stage("validator"),
                _validate_sql,
                complete_summary=lambda summary: summary,
            )
        except SqlGuardrailError as exc:
            if (
                attempt < max_attempts - 1
                and exc.code == "unknown_column"
                and plan is not None
                and exc.unknown_columns
            ):
                repair_context = (
                    f"Rejected SQL:\n{plan.sql}\n"
                    f"{build_unknown_column_repair_hint(plan.sql, exc.unknown_columns, column_context, dialect)}"
                )
                continue
            return _SqlTurnResult(
                text=exc.user_message,
                user_query=query,
                langsmith_run_id=get_langsmith_run_id(),
            )
        except Exception as exc:
            _log.warning("sql plan failed connection=%s attempt=%s: %s", conn_id, attempt + 1, exc)
            if attempt < max_attempts - 1:
                repair_context = (
                    "Previous response did not include executable read-only SQL in the sql field. "
                    "Return JSON with a complete SELECT (or WITH ... SELECT) using only the catalog."
                )
                continue
            detail = str(exc).strip()
            if detail and len(detail) < 200 and "api_key" not in detail.lower():
                text = f"I could not build a safe SQL query for that question. ({detail})"
            else:
                text = (
                    "I could not build a safe SQL query for that question. "
                    "Try rephrasing or narrowing the scope."
                )
            return _SqlTurnResult(
                text=text,
                user_query=query,
                langsmith_run_id=get_langsmith_run_id(),
            )

        try:

            async def _execute_sql() -> str:
                nonlocal columns, rows
                columns, rows = await run_sql_query(pool_entry, sql)
                return f"Returned {len(rows)} row(s)."

            await catalog_stage(
                progress,
                "executer",
                _stage("executer"),
                _execute_sql,
                complete_summary=lambda summary: summary,
            )
            break
        except Exception as exc:
            _log.warning(
                "sql execute failed connection=%s attempt=%s: %s",
                conn_id,
                attempt + 1,
                exc,
            )
            if attempt == 0:
                repair_context = f"Failed SQL:\n{sql}\nError:\n{exc}"
                continue
            return _SqlTurnResult(
                text=_execution_user_message(exc),
                user_query=query,
                sql_query=sql,
                langsmith_run_id=get_langsmith_run_id(),
            )

    if plan is None:
        return _SqlTurnResult(
            text="I could not build a SQL query for that question.",
            user_query=query,
            langsmith_run_id=get_langsmith_run_id(),
        )

    async def _compose_answer() -> str:
        summary = await narrate_analytical_answer(
            question=query,
            rows=rows,
            columns=columns,
            plan_explanation=plan.explanation.strip(),
        )
        if not summary:
            summary = plan.explanation.strip() or f"Returned {len(rows)} row(s)."
        if rows and columns and len(summary) < 80:
            summary += f" Columns: {', '.join(columns[:12])}{'…' if len(columns) > 12 else ''}."
        return summary

    summary = await catalog_stage(
        progress,
        "explainer",
        _stage("explainer"),
        _compose_answer,
        complete_summary=lambda text: "Answer ready",
    )

    pipeline_summary = {
        "engine": dialect,
        "tables_used": [],
        "syntax_valid": True,
        "rows_count": len(rows),
        "path": "sql_catalog_direct",
    }

    return _SqlTurnResult(
        text=summary,
        user_query=query,
        sql_query=sql,
        query_result=rows,
        columns=columns,
        langsmith_run_id=get_langsmith_run_id(),
        pipeline_summary=pipeline_summary,
    )


async def execute_sql_catalog_turn(
    *,
    query: str,
    connection: Connection,
    catalog_snapshot: Any,
    catalog_pins: dict[str, Any],
    chat_history: list[dict[str, Any]] | None,
    effective_tables: list[str] | None = None,
    user_name: str = "",
    user_tz: str | None = None,
    user_localtime: str | None = None,
    prior_sql: str = "",
) -> _SqlTurnResult:
    """Run one catalog-direct SQL turn (no SSE); for graph fallback retry."""
    return await _execute_sql_turn(
        query=query,
        connection=connection,
        catalog_snapshot=catalog_snapshot,
        catalog_pins=catalog_pins,
        chat_history=chat_history,
        effective_tables=effective_tables,
        user_name=user_name,
        user_tz=user_tz,
        user_localtime=user_localtime,
        progress=None,
        prior_sql=prior_sql,
    )


async def stream_sql_catalog_chat_events(
    *,
    query: str,
    connection: Connection,
    catalog_snapshot: Any,
    catalog_pins: dict[str, Any],
    chat_history: list[dict[str, Any]] | None,
    db_session_id: int,
    db: AsyncSession,
    effective_tables: list[str] | None = None,
    user_name: str = "",
    user_tz: str | None = None,
    user_localtime: str | None = None,
) -> AsyncGenerator[str, None]:
    _history_snippet = ""
    if chat_history:
        _history_snippet = "\n".join(
            f"{m.get('role', 'user')}: {m.get('content', '')}"
            for m in chat_history[-4:]
        )
    emit_progress = not is_catalog_non_data_question(query, _history_snippet)

    async def _run_turn(progress: CatalogProgress | None) -> _SqlTurnResult:
        return await _execute_sql_turn(
            query=query,
            connection=connection,
            catalog_snapshot=catalog_snapshot,
            catalog_pins=catalog_pins,
            chat_history=chat_history,
            effective_tables=effective_tables,
            user_name=user_name,
            user_tz=user_tz,
            user_localtime=user_localtime,
            progress=progress,
        )

    async def _answer(turn: _SqlTurnResult) -> AsyncGenerator[str, None]:
        async for event in _emit_answer(turn=turn, db_session_id=db_session_id, db=db):
            yield event

    async for event in stream_catalog_turn(
        engine="sql",
        execute_turn=_run_turn,
        emit_answer=_answer,
        emit_progress=emit_progress,
    ):
        yield event
