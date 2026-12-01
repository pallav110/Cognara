"""SSE stream for MongoDB-backed simple NL chat."""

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
from simple_nlsql.mongo.catalog_context import (
    catalog_collection_names,
    format_catalog_for_prompt,
    jev_collection_names,
    resolve_mongo_jev_planner_catalog,
)
from simple_nlsql.mongo.executor import execute_mongo_pipeline
from simple_nlsql.mongo.guardrails import (
    MongoGuardrailError,
    is_mongo_date_coercion_error,
    normalize_mongo_timezone,
    normalize_pipeline_timezones,
    validate_collection_name,
    ensure_active_documents_match,
    validate_pipeline,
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
from simple_nlsql.mongo.planner import plan_mongo_query
from simple_nlsql.mongo.tracing import get_langsmith_run_id, traceable

_log = logging.getLogger("simple_nlsql.mongo.stream")

# Last collection the planner resolved for a connection. A Mongo aggregation
# pipeline carries no collection name, so playground run mode uses this to
# execute a caller-edited pipeline against the same collection the planner
# picked, exactly as chat/dashboard/report do.
_LAST_COLLECTION_TTL_SECONDS = 60 * 60 * 24
_LAST_COLLECTION_KEY = "mongo:last_collection:{connection_id}"


async def remember_mongo_collection(connection_id: int, collection: str) -> None:
    name = str(collection or "").strip()
    if not name:
        return
    try:
        from services.cache import redis_manager

        client = redis_manager.redis_client
        if client:
            await client.setex(
                _LAST_COLLECTION_KEY.format(connection_id=int(connection_id)),
                _LAST_COLLECTION_TTL_SECONDS,
                name,
            )
    except Exception as exc:  # pragma: no cover - cache is best-effort
        _log.debug("mongo collection memory skipped connection=%s: %s", connection_id, exc)


async def recall_mongo_collection(connection_id: int) -> str:
    try:
        from services.cache import redis_manager

        client = redis_manager.redis_client
        if not client:
            return ""
        value = await client.get(_LAST_COLLECTION_KEY.format(connection_id=int(connection_id)))
        if isinstance(value, bytes):
            value = value.decode("utf-8", "ignore")
        return str(value or "").strip()
    except Exception as exc:  # pragma: no cover - cache is best-effort
        _log.debug("mongo collection recall failed connection=%s: %s", connection_id, exc)
        return ""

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

_MONGO_GREETING_REPLY = (
    "Hello! I'm connected to your MongoDB data. Ask a question about your collections "
    "(for example: how many users are there, or total orders by status?)."
)

_EMPTY_ROWS_SUFFIX = (
    " The aggregation ran successfully but matched no documents — often because "
    "date filters do not match how values are stored (string vs BSON Date), or "
    "there is no data in that time range."
)


def _build_mongo_turn_summary(
    *,
    explanation: str,
    collection: str,
    rows: list,
    columns: list[str],
    retried_after_empty: bool = False,
) -> str:
    if rows:
        summary = explanation.strip() or f"Returned {len(rows)} row(s) from `{collection}`."
        summary += f" Columns: {', '.join(columns[:12])}{'…' if len(columns) > 12 else ''}."
        return summary

    base = explanation.strip() or f"Query on `{collection}` returned no rows."
    if retried_after_empty:
        base = f"{base} (Retried with adjusted date handling.)"
    return base + _EMPTY_ROWS_SUFFIX


@dataclass
class _MongoTurnResult:
    text: str
    user_query: str
    sql_query: str = ""
    query_result: list[dict[str, Any]] = field(default_factory=list)
    columns: list[str] | None = None
    mongo_collection: str | None = None
    langsmith_run_id: str | None = None
    pipeline_summary: dict[str, Any] | None = None


def _is_conversational_query(question: str) -> bool:
    """Greetings / small talk — do not run aggregation planning."""
    normalized = " ".join(str(question or "").strip().lower().rstrip(".!?,;").split())
    if not normalized:
        return True
    if normalized in _CONVERSATIONAL_PHRASES:
        return True
    words = normalized.split()
    if len(words) <= 4 and all(word in _CONVERSATIONAL_TOKENS for word in words):
        return True
    return False


def _catalog_blocked_message(catalog_pins: dict[str, Any]) -> str | None:
    if catalog_pins.get("catalog_source") == "unavailable":
        return str(
            catalog_pins.get("schema_explorer_blocked_message")
            or catalog_pins.get("final_response")
            or "Schema catalog is not available for this connection yet."
        )
    return None


async def _emit_answer(
    *,
    turn: _MongoTurnResult,
    db_session_id: int,
    db: AsyncSession,
) -> AsyncGenerator[str, None]:
    turn_artifact: dict[str, Any] = {"user_query": turn.user_query}
    if turn.langsmith_run_id:
        turn_artifact["langsmith_run_id"] = turn.langsmith_run_id
    if turn.mongo_collection:
        turn_artifact["mongo_collection"] = turn.mongo_collection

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
    if turn.mongo_collection:
        payload["mongo_collection"] = turn.mongo_collection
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


@traceable(name="mongo_chat", run_type="chain")
async def _execute_mongo_turn(
    *,
    query: str,
    connection: Connection,
    catalog_snapshot: Any,
    catalog_pins: dict[str, Any],
    chat_history: list[dict[str, Any]] | None,
    user_tz: str | None = None,
    user_localtime: str | None = None,
    user_name: str = "",
    progress: CatalogProgress | None,
    prior_sql: str = "",
    jev_catalog: Any | None = None,
    db: AsyncSession | None = None,
    company_code_for_jev: str = "",
) -> _MongoTurnResult:
    """Plan, guard, and execute one Mongo chat turn under a single LangSmith root run."""
    _stage = lambda node: stage_message("mongodb", node)
    blocked = _catalog_blocked_message(catalog_pins)
    if blocked:
        return _MongoTurnResult(
            text=blocked,
            user_query=query,
            langsmith_run_id=get_langsmith_run_id(),
        )

    if _is_conversational_query(query):
        return _MongoTurnResult(
            text=_MONGO_GREETING_REPLY,
            user_query=query,
            langsmith_run_id=get_langsmith_run_id(),
        )

    conn_id = int(connection.id)
    if conn_id not in connection_pool.pools:
        return _MongoTurnResult(
            text="Could not connect to the MongoDB data source. Check connection settings.",
            user_query=query,
            langsmith_run_id=get_langsmith_run_id(),
        )

    company_code = str(
        company_code_for_jev
        or getattr(connection, "company_code", "")
        or ""
    )
    if jev_catalog is not None:
        jev_catalog, catalog_text = await resolve_mongo_jev_planner_catalog(
            db,
            connection=connection,
            company_code=company_code,
            jev_catalog=jev_catalog,
        )
        allowed = jev_collection_names(jev_catalog)
    else:
        allowed = catalog_collection_names(catalog_snapshot)
        catalog_text = format_catalog_for_prompt(catalog_snapshot)

    user_tz = normalize_mongo_timezone(user_tz) or user_tz

    async def _understand_turn() -> Any:
        kb_text = ""
        try:
            from simple_nlsql.mongo.kb_context import fetch_mongo_kb_context

            kb_ctx = await fetch_mongo_kb_context(
                question=query,
                company_code=company_code,
                connection_id=conn_id,
                collection_names=sorted(allowed) if allowed else None,
            )
            kb_text = kb_ctx.text or ""
            if kb_ctx.degraded:
                _log.info(
                    "mongo kb context degraded connection=%s reason=%s",
                    conn_id,
                    kb_ctx.reason,
                )
        except Exception as exc:
            _log.warning("mongo kb context inject skipped connection=%s: %s", conn_id, exc)

        turn_ctx = build_turn_context(
            question=query,
            connection=connection,
            scope_names=sorted(allowed) if allowed else [],
            kb_context_text=kb_text,
            user_name=user_name,
            company_code=company_code,
            user_tz=user_tz,
            user_localtime=user_localtime,
            chat_history=chat_history,
            engine="mongodb",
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
            "mongo catalog-direct non-data turn connection=%s kind=%s",
            conn_id,
            non_data.kind,
        )
        return _MongoTurnResult(
            text=non_data.text,
            user_query=query,
            langsmith_run_id=get_langsmith_run_id(),
        )
    if non_data is not None and (prior_sql or "").strip():
        _log.info(
            "mongo catalog-direct skipping non-data kind=%s (widget assist prior_sql present)",
            non_data.kind,
        )

    client = connection_pool.pools[conn_id]["pool"]
    timeout_ms = int(getattr(connection, "statement_timeout_ms", None) or 30_000)
    repair_context = ""
    plan = None
    collection = ""
    pipeline: list[dict[str, Any]] = []
    columns: list[str] = []
    rows: list[dict[str, Any]] = []
    retried_after_empty = False

    for attempt in range(2):
        try:

            async def _plan_mongo() -> str:
                nonlocal plan
                plan = await plan_mongo_query(
                    question=query,
                    catalog_text=catalog_text,
                    chat_history=chat_history,
                    kb_context_text=kb_text,
                    user_tz=user_tz,
                    user_localtime=user_localtime,
                    repair_context=repair_context,
                )
                return (plan.explanation or "").strip() or "Pipeline drafted"

            await catalog_stage(
                progress,
                "sql_from_evidence",
                _stage("sql_from_evidence"),
                _plan_mongo,
                complete_summary=lambda summary: summary,
            )

            async def _validate_mongo() -> str:
                nonlocal collection, pipeline
                assert plan is not None
                collection = validate_collection_name(plan.collection, allowed_collections=allowed)
                pipeline = ensure_active_documents_match(
                    normalize_pipeline_timezones(
                        validate_pipeline(plan.pipeline, allowed_collections=allowed)
                    ),
                    catalog_text=catalog_text,
                )
                await remember_mongo_collection(conn_id, plan.collection)
                return "Pipeline validated"

            await catalog_stage(
                progress,
                "validator",
                _stage("validator"),
                _validate_mongo,
                complete_summary=lambda summary: summary,
            )
        except MongoGuardrailError as exc:
            return _MongoTurnResult(
                text=exc.user_message,
                user_query=query,
                langsmith_run_id=get_langsmith_run_id(),
            )
        except Exception as exc:
            _log.exception("mongo plan failed connection=%s: %s", conn_id, exc)
            detail = str(exc).strip()
            if detail and len(detail) < 200 and "api_key" not in detail.lower():
                text = (
                    "I could not build a safe MongoDB query for that question. "
                    f"({detail})"
                )
            else:
                text = (
                    "I could not build a safe MongoDB query for that question. "
                    "Try rephrasing or narrowing the scope."
                )
            return _MongoTurnResult(
                text=text,
                user_query=query,
                langsmith_run_id=get_langsmith_run_id(),
            )

        try:

            async def _execute_mongo() -> str:
                nonlocal columns, rows, pipeline, collection
                _collection, _pipeline, columns, rows = await execute_mongo_pipeline(
                    client,
                    database_name=str(connection.database or ""),
                    collection_name=collection,
                    pipeline=pipeline,
                    allowed_collections=allowed,
                    max_time_ms=timeout_ms,
                )
                collection, pipeline = _collection, _pipeline
                return f"Returned {len(rows)} row(s)."

            await catalog_stage(
                progress,
                "executer",
                _stage("executer"),
                _execute_mongo,
                complete_summary=lambda summary: summary,
            )
        except Exception as exc:
            if attempt == 0 and is_mongo_date_coercion_error(exc):
                _log.info(
                    "mongo date coercion error connection=%s collection=%s — "
                    "replan with date repair",
                    conn_id,
                    collection,
                )
                retried_after_empty = True
                repair_context = (
                    f"Collection: {collection}\n"
                    f"Pipeline JSON: {json.dumps(pipeline, default=str)}\n"
                    "MongoDB rejected the pipeline: "
                    f"{str(exc).strip()[:400]}\n"
                    "The date field is stored as a string, not a BSON date. "
                    "Wrap it in $convert with onError/onNull set, or use "
                    "$toDate / $dateFromString, before using it in $dateTrunc, "
                    "$match or $group."
                )
                continue
            _log.warning("mongo execute failed connection=%s: %s", conn_id, exc)
            return _MongoTurnResult(
                text="The MongoDB query failed or timed out. Try a simpler question or check sync status.",
                user_query=query,
                langsmith_run_id=get_langsmith_run_id(),
            )

        if rows or attempt == 1:
            break
        retried_after_empty = True
        _log.info(
            "mongo empty result connection=%s collection=%s — replan with date repair",
            conn_id,
            collection,
        )
        repair_context = (
            f"Collection: {collection}\n"
            f"Pipeline JSON: {json.dumps(pipeline, default=str)}\n"
            "Returned 0 rows. Coerce date/time fields with $convert/$toDate/$dateFromString "
            "before $match or $group. Ensure $$NOW is used for relative windows."
        )

    assert plan is not None
    pipeline_json = json.dumps(pipeline, default=str)

    async def _compose_answer() -> str:
        if rows:
            summary = await narrate_analytical_answer(
                question=query,
                rows=rows,
                columns=columns,
                plan_explanation=plan.explanation,
            )
        else:
            summary = _build_mongo_turn_summary(
                explanation=plan.explanation,
                collection=collection,
                rows=rows,
                columns=columns,
                retried_after_empty=retried_after_empty and not rows,
            )
        return summary

    summary = await catalog_stage(
        progress,
        "explainer",
        _stage("explainer"),
        _compose_answer,
        complete_summary=lambda _text: "Answer ready",
    )

    pipeline_summary = {
        "engine": "mongodb",
        "mongo_collection": collection,
        "tables_used": [collection],
        "syntax_valid": True,
        "rows_count": len(rows),
    }

    return _MongoTurnResult(
        text=summary,
        user_query=query,
        sql_query=pipeline_json,
        query_result=rows,
        columns=columns,
        mongo_collection=collection,
        langsmith_run_id=get_langsmith_run_id(),
        pipeline_summary=pipeline_summary,
    )


async def execute_mongo_catalog_turn(
    *,
    query: str,
    connection: Connection,
    catalog_snapshot: Any,
    catalog_pins: dict[str, Any],
    chat_history: list[dict[str, Any]] | None,
    user_tz: str | None = None,
    user_localtime: str | None = None,
    user_name: str = "",
    prior_sql: str = "",
    db: AsyncSession | None = None,
    company_code_for_jev: str = "",
) -> _MongoTurnResult:
    """Run one MetaKB-backed Mongo turn (no SSE); for assist / graph fallback."""
    return await _execute_mongo_turn(
        query=query,
        connection=connection,
        catalog_snapshot=catalog_snapshot,
        catalog_pins=catalog_pins,
        chat_history=chat_history,
        user_tz=user_tz,
        user_localtime=user_localtime,
        user_name=user_name,
        progress=None,
        prior_sql=prior_sql,
        db=db,
        company_code_for_jev=company_code_for_jev,
    )


async def execute_mongo_jev_turn(
    *,
    query: str,
    connection: Connection,
    jev_catalog: Any,
    chat_history: list[dict[str, Any]] | None,
    user_tz: str | None = None,
    user_localtime: str | None = None,
    user_name: str = "",
    prior_sql: str = "",
    db: AsyncSession | None = None,
    company_code: str = "",
) -> _MongoTurnResult:
    """Run one JEV-Luna Mongo turn (no SSE); dashboard/report/chat parity."""
    jev_pins = {"catalog_source": "jev_luna"}
    return await _execute_mongo_turn(
        query=query,
        connection=connection,
        catalog_snapshot=None,
        catalog_pins=jev_pins,
        chat_history=chat_history,
        user_tz=user_tz,
        user_localtime=user_localtime,
        user_name=user_name,
        progress=None,
        prior_sql=prior_sql,
        jev_catalog=jev_catalog,
        db=db,
        company_code_for_jev=company_code,
    )


async def stream_mongo_chat_events(
    *,
    query: str,
    connection: Connection,
    catalog_snapshot: Any,
    catalog_pins: dict[str, Any],
    chat_history: list[dict[str, Any]] | None,
    db_session_id: int,
    db: AsyncSession,
    user_tz: str | None = None,
    user_localtime: str | None = None,
    user_name: str = "",
) -> AsyncGenerator[str, None]:
    _history_snippet = ""
    if chat_history:
        _history_snippet = "\n".join(
            f"{m.get('role', 'user')}: {m.get('content', '')}"
            for m in chat_history[-4:]
        )
    emit_progress = not is_catalog_non_data_question(query, _history_snippet)

    async def _run_turn(progress: CatalogProgress | None) -> _MongoTurnResult:
        return await _execute_mongo_turn(
            query=query,
            connection=connection,
            catalog_snapshot=catalog_snapshot,
            catalog_pins=catalog_pins,
            chat_history=chat_history,
            user_tz=user_tz,
            user_localtime=user_localtime,
            user_name=user_name,
            progress=progress,
        )

    async def _answer(turn: _MongoTurnResult) -> AsyncGenerator[str, None]:
        async for event in _emit_answer(turn=turn, db_session_id=db_session_id, db=db):
            yield event

    async for event in stream_catalog_turn(
        engine="mongodb",
        execute_turn=_run_turn,
        emit_answer=_answer,
        emit_progress=emit_progress,
    ):
        yield event


async def stream_mongo_jev_chat_events(
    *,
    query: str,
    connection: Connection,
    chat_history: list[dict[str, Any]] | None,
    db_session_id: int,
    db: AsyncSession,
    company_code: str,
    user_tz: str | None = None,
    user_localtime: str | None = None,
    user_name: str = "",
) -> AsyncGenerator[str, None]:
    """Mongo chat using Jev-Luna schema snapshot (KB not published / gate blocked)."""
    from jev_nlsql.store import load_ready_snapshot

    loaded = await load_ready_snapshot(
        db,
        company_code=str(company_code or ""),
        connection_id=int(connection.id),
    )
    if loaded is None or loaded.catalog is None:
        turn = _MongoTurnResult(
            text=(
                "Jev-Luna schema is not ready for this connection yet. "
                "Complete connection sync or retry schema compile, then ask again."
            ),
            user_query=query,
            langsmith_run_id=get_langsmith_run_id(),
        )
        async for event in _emit_answer(turn=turn, db_session_id=db_session_id, db=db):
            yield event
        return

    jev_pins = {"catalog_source": "jev_luna"}
    _history_snippet = ""
    if chat_history:
        _history_snippet = "\n".join(
            f"{m.get('role', 'user')}: {m.get('content', '')}"
            for m in chat_history[-4:]
        )
    emit_progress = not is_catalog_non_data_question(query, _history_snippet)

    async def _run_turn(progress: CatalogProgress | None) -> _MongoTurnResult:
        return await _execute_mongo_turn(
            query=query,
            connection=connection,
            catalog_snapshot=None,
            catalog_pins=jev_pins,
            chat_history=chat_history,
            user_tz=user_tz,
            user_localtime=user_localtime,
            user_name=user_name,
            progress=progress,
            jev_catalog=loaded.catalog,
            db=db,
            company_code_for_jev=company_code,
        )

    async def _answer(turn: _MongoTurnResult) -> AsyncGenerator[str, None]:
        async for event in _emit_answer(turn=turn, db_session_id=db_session_id, db=db):
            yield event

    async for event in stream_catalog_turn(
        engine="mongodb",
        execute_turn=_run_turn,
        emit_answer=_answer,
        emit_progress=emit_progress,
    ):
        yield event
