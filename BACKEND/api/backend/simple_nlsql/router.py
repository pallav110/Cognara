"""HTTP router for POST /simple-nl-sql/stream (Phase 4)."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
from contextlib import suppress
from typing import Any, AsyncGenerator, Optional, Union

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from langgraph.types import Command
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import get_db
from core.dependencies import get_current_user
from models import User
from nlsql.agent_core.memory import (
    ensure_session,
    load_chat_history,
    log_chat_history_debug,
    persist_assistant_turn,
    persist_user_turn,
)
from nlsql.agent_core.tools import register_langchain_db
from nlsql.checkpointer import ensure_checkpointer_setup
from nlsql.nodes.mini_explainer import SOCIAL_REPLY_TEXT, is_social_reply
from nlsql.sse_contract import build_complete_event, build_terminal_agent_step
from services.agent_connection_utils import ensure_connection_pool_and_langchain_db
from services.schema_cache import get_cached_table_names
from services.table_recommendation_service import ensure_effective_table_names
from simple_nlsql.flow_log import start_flow_log
from simple_nlsql.graph import get_graph
from simple_nlsql.settings import (
    GRAPH_RECURSION_LIMIT,
    SIMPLE_NLSQL_AGENT_LOG,
    SIMPLE_NLSQL_AGENT_LOG_PATH,
    SIMPLE_NLSQL_CONNECTION_ALLOWLIST,
    SIMPLE_NLSQL_ENABLED,
)
from simple_nlsql.state import SimpleNLSQLState
from simple_nlsql.streaming import stream_graph_events
from utils.permissions import get_accessible_connection_or_raise

_log = logging.getLogger("simple_nlsql.router")

# ---------------------------------------------------------------------------
# simple-nlsql-agent_logs.txt — file-based debug logger for simple_nlsql.
# Flow tracing (node I/O, LLM output, tools) goes to simple-nlsql-flow-log.txt
# via simple_nlsql.flow_log (enabled by default with SIMPLE_NLSQL_FLOW_LOG).
# ---------------------------------------------------------------------------
if SIMPLE_NLSQL_AGENT_LOG:
    try:
        SIMPLE_NLSQL_AGENT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        _agent_log_handler = logging.FileHandler(
            SIMPLE_NLSQL_AGENT_LOG_PATH,
            mode="a",
            encoding="utf-8",
        )
        _agent_log_handler.setFormatter(
            logging.Formatter(
                "[%(asctime)s] [%(name)s] %(levelname)s: %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        _agent_log_handler.setLevel(logging.DEBUG)

        for _ln in (
            "simple_nlsql.router",
            "simple_nlsql.graph",
            "simple_nlsql.streaming",
            "simple_nlsql.reflector",
            "simple_nlsql.nodes.sql_from_evidence",
            "simple_nlsql.nodes.bridge_sql",
            "simple_nlsql.nodes.explorer",
            "simple_nlsql.nodes.snapshot_pin",
            "simple_nlsql.schema_explorer.term_expand",
            "simple_nlsql.schema_explorer.graph",
        ):
            _module_logger = logging.getLogger(_ln)
            _module_logger.setLevel(logging.DEBUG)
            if not any(
                isinstance(handler, logging.FileHandler)
                and getattr(handler, "baseFilename", "") == _agent_log_handler.baseFilename
                for handler in _module_logger.handlers
            ):
                _module_logger.addHandler(_agent_log_handler)
    except OSError as exc:
        _log.warning(
            "[router] could not open agent log file %s: %s",
            SIMPLE_NLSQL_AGENT_LOG_PATH,
            exc,
        )

router = APIRouter(prefix="/simple-nl-sql", tags=["simple-nl-sql"])


class StreamRequest(BaseModel):
    query: str
    connection_id: Optional[str] = None
    session_id: Optional[str] = None
    resume_answer: Optional[Union[str, dict, list]] = None
    sql_only: Optional[bool] = False
    run_sql: Optional[str] = None


def _not_enabled() -> None:
    raise HTTPException(status_code=404, detail="Simple NL-SQL endpoint is not enabled")


def _check_allowlist(connection_id: str) -> None:
    if not SIMPLE_NLSQL_CONNECTION_ALLOWLIST:
        return
    if connection_id not in SIMPLE_NLSQL_CONNECTION_ALLOWLIST:
        raise HTTPException(status_code=404, detail="Connection not enabled for Simple NL-SQL")


def _fresh_query_reset_fields() -> dict[str, Any]:
    """Transient checkpoint keys cleared on each new question.

    LangGraph merges ``graph_input`` with the prior thread checkpoint, so omitted
    keys would otherwise keep stale SQL, results, and explorer state.
    """
    return {
        "intent_classification": {},
        "follow_up_type": "new",
        "structured_intent": {},
        "grounded_tables": [],
        "column_context": {},
        "join_conditions": [],
        "join_proofs": {},
        "assembled_context": None,
        "schema_commitments": [],
        "generated_sql": "",
        "sql_explanation": "",
        "sql_retry_count": 0,
        "validation_passed": False,
        "validation_errors": [],
        "query_result": [],
        "execution_error": None,
        "raw_execution_error": None,
        "rows_count": 0,
        "reflection_count": 0,
        "reflection_feedback": [],
        "reflection_decision": "",
        "reflection_strategy": "",
        "candidate_grains": [],
        "active_grain_index": 0,
        "tried_grains": [],
        "best_result_snapshot": {},
        "response_type": "answer",
        "chart_spec": None,
        "final_response": "",
        "response_mode": "conversational",
        "claim_verification": {},
        "schema_explorer_result": {},
        "explorer_outcome": "",
        "sql_pack": "",
        "schema_explorer_blocked": False,
        "schema_explorer_blocked_message": "",
        "catalog_source": "",
        "metakb_catalog_id": None,
        "metakb_generation": None,
        "metakb_snapshot_fingerprint": None,
        "metakb_scope_fingerprint": None,
        "metakb_omissions": [],
        "explorer_rerun": False,
        "explorer_required_reads": [],
        "grain_reexplore": False,
        "mini_explainer_pending_clarification": {},
        "mini_explainer_pending_intent_clarification": {},
    }


def _sse_heartbeat_seconds() -> float:
    try:
        configured = float(os.getenv("NLSQL_SSE_HEARTBEAT_SECONDS", "10"))
    except (TypeError, ValueError):
        configured = 10.0
    return min(max(configured, 1.0), 60.0)


async def _stream_with_heartbeat(
    source: AsyncGenerator[str, None],
    *,
    heartbeat_seconds: float,
    stream_id: str,
) -> AsyncGenerator[str, None]:
    iterator = source.__aiter__()
    pending: asyncio.Task | None = None
    yield ": stream-open\n\n"
    try:
        pending = asyncio.create_task(iterator.__anext__())
        while True:
            completed, _ = await asyncio.wait({pending}, timeout=heartbeat_seconds)
            if not completed:
                yield ": keep-alive\n\n"
                continue
            try:
                event = pending.result()
            except StopAsyncIteration:
                return
            pending = None
            yield event
            pending = asyncio.create_task(iterator.__anext__())
    except asyncio.CancelledError:
        _log.info("[router] SSE stream cancelled stream_id=%s", stream_id)
        return
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
        if pending is not None:
            with suppress(asyncio.CancelledError, StopAsyncIteration):
                await pending
        close = getattr(iterator, "aclose", None)
        if close is not None:
            with suppress(asyncio.CancelledError, RuntimeError):
                await close()


async def drop_thread_checkpoint(graph, config: dict) -> None:
    thread_id = str((config.get("configurable") or {}).get("thread_id") or "")
    if not thread_id:
        return
    saver = getattr(graph, "checkpointer", None)
    if saver is None:
        return
    try:
        if hasattr(saver, "adelete_thread"):
            await saver.adelete_thread(thread_id)
        elif hasattr(saver, "delete_thread"):
            result = saver.delete_thread(thread_id)
            if inspect.isawaitable(result):
                await result
    except Exception as exc:
        _log.warning("[router] could not drop checkpoint thread_id=%s: %s", thread_id, exc)


@router.post("/stream")
async def stream_simple_nl_sql(
    body: StreamRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    if not SIMPLE_NLSQL_ENABLED:
        _not_enabled()

    query = (body.query or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="query cannot be empty")

    company_code = str(getattr(current_user, "company_id", "") or "")
    user_id = str(getattr(current_user, "id", "") or "")

    try:
        conn_id_int = int(body.connection_id) if body.connection_id and body.connection_id.isdigit() else 0
    except (TypeError, ValueError):
        conn_id_int = 0

    db_connection_id: Optional[int] = conn_id_int if conn_id_int > 0 else None
    connection_error: Optional[str] = None
    connection_obj = None
    langchain_db = None
    catalog_tables: list[str] = []
    effective_tables: list[str] = []
    sql_dialect = "mysql"
    db_type = "mysql"

    if conn_id_int > 0:
        _check_allowlist(str(conn_id_int))
        try:
            connection_obj = await get_accessible_connection_or_raise(
                db,
                connection_id=conn_id_int,
                current_user=current_user,
            )
            conn_id_int = connection_obj.id
            db_connection_id = conn_id_int
            connection_id = str(conn_id_int)

            langchain_db, conn_err = await ensure_connection_pool_and_langchain_db(
                connection_obj,
                db=db,
                user=current_user,
            )
            if langchain_db:
                register_langchain_db(conn_id_int, langchain_db)
                sql_dialect = str(getattr(langchain_db, "dialect", "mysql") or "mysql").lower()
                db_type = str(getattr(connection_obj, "type", sql_dialect) or sql_dialect).lower()
                raw_tables = await get_cached_table_names(conn_id_int, langchain_db, current_user.id)
                catalog_tables = [str(t) for t in raw_tables if str(t).strip()]
                effective_tables = await ensure_effective_table_names(
                    db,
                    user=current_user,
                    connection=connection_obj,
                    available_table_names=raw_tables,
                )
            elif conn_err:
                connection_error = conn_err
        except HTTPException as exc:
            connection_error = str(exc.detail)
            connection_id = str(conn_id_int)
    else:
        connection_error = "No connection provided"
        connection_id = ""

    db_session_id = await ensure_session(
        user_id=int(user_id) if user_id.isdigit() else 0,
        connection_id=db_connection_id,
        session_id=body.session_id,
        db=db,
    )

    chat_history = await load_chat_history(db_session_id, db)
    thread_id = f"simple-nlsql:{db_session_id}"

    catalog_readiness = None
    catalog_snapshot = None
    catalog_pins: dict[str, Any] = {}
    metakb_scope_tables = catalog_tables if catalog_tables else effective_tables
    if (
        not connection_error
        and db_connection_id
        and company_code
        and (metakb_scope_tables or db_type == "mongodb")
    ):
        try:
            from simple_nlsql.catalog_resolve import resolve_catalog_context

            catalog_readiness, catalog_snapshot, catalog_pins = await resolve_catalog_context(
                db,
                company_code=company_code,
                connection_id=db_connection_id,
                effective_tables=metakb_scope_tables,
            )
            _log.info(
                "[router] catalog resolved source=%s catalog_id=%s generation=%s tables=%d",
                catalog_pins.get("catalog_source"),
                catalog_pins.get("metakb_catalog_id"),
                catalog_pins.get("metakb_generation"),
                len(metakb_scope_tables),
            )
        except Exception as exc:
            _log.warning(
                "[router] catalog resolve failed connection=%s: %s",
                db_connection_id,
                exc,
            )

    await ensure_checkpointer_setup()
    graph = get_graph()
    config: dict[str, Any] = {
        "recursion_limit": GRAPH_RECURSION_LIMIT,
        "configurable": {
            "thread_id": thread_id,
            "db": db,
            "connection": connection_obj,
            "user": current_user,
            "is_admin": current_user.is_admin(),
            "catalog_readiness": catalog_readiness,
            "catalog_snapshot": catalog_snapshot,
        },
    }

    is_skip = query.lower() == "skip" or str(body.resume_answer or "").strip().lower() == "skip"
    is_resume = bool(body.resume_answer) and not is_skip

    if is_resume:
        try:
            snapshot = graph.get_state(config)
            has_pending_interrupt = any(
                getattr(task, "interrupts", None)
                for task in (getattr(snapshot, "tasks", None) or [])
            )
        except Exception:
            has_pending_interrupt = False
        if not has_pending_interrupt:
            query = str(body.resume_answer or "").strip() or query
            is_resume = False

    if not is_resume:
        await persist_user_turn(
            session_id_int=db_session_id,
            query="skip" if is_skip else query,
            connection_id=db_connection_id,
            db=db,
        )

    use_full_nlsql_graph = False
    nlsql_ready = False
    if (
        not is_resume
        and not is_skip
        and company_code
        and db_connection_id
        and not (body.run_sql or "").strip()
    ):
        from simple_nlsql.chat_routing import should_use_full_nlsql_graph

        use_full_nlsql_graph, _chat_route_meta = await should_use_full_nlsql_graph(
            db,
            company_code=company_code,
            connection_id=int(db_connection_id),
            query=query,
            db_type=str(db_type or ""),
        )
        nlsql_ready = bool(_chat_route_meta.get("nlsql_ready"))

    if (
        not is_resume
        and not is_skip
        and not use_full_nlsql_graph
        and nlsql_ready
        and db_type == "mongodb"
        and not (body.run_sql or "").strip()
        and connection_obj is not None
        and not connection_error
    ):
        from simple_nlsql.mongo import stream_mongo_chat_events

        from simple_nlsql.stream_session import catalog_direct_db_session

        async def _mongo_stream() -> AsyncGenerator[str, None]:
            async with catalog_direct_db_session(int(db_connection_id)) as (stream_db, stream_conn):
                async for event in stream_mongo_chat_events(
                    query=query,
                    connection=stream_conn,
                    catalog_snapshot=catalog_snapshot,
                    catalog_pins=catalog_pins,
                    chat_history=chat_history or [],
                    db_session_id=db_session_id,
                    db=stream_db,
                    user_tz=request.headers.get("X-User-Timezone", "UTC"),
                    user_localtime=request.headers.get("X-User-Localtime", ""),
                ):
                    yield event

        return StreamingResponse(
            _stream_with_heartbeat(
                _mongo_stream(),
                heartbeat_seconds=_sse_heartbeat_seconds(),
                stream_id=thread_id,
            ),
            media_type="text/event-stream",
            headers={
                "X-Accel-Buffering": "no",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
            },
        )

    from simple_nlsql.sql import should_route_sql_catalog_direct, stream_sql_catalog_chat_events

    if (
        not is_resume
        and not is_skip
        and not use_full_nlsql_graph
        and should_route_sql_catalog_direct(
            db_type=db_type,
            catalog_pins=catalog_pins,
            catalog_snapshot=catalog_snapshot,
            nlsql_ready=nlsql_ready,
        )
        and not (body.run_sql or "").strip()
        and connection_obj is not None
        and not connection_error
    ):
        scope_tables = metakb_scope_tables if metakb_scope_tables else effective_tables

        from simple_nlsql.stream_session import catalog_direct_db_session

        async def _sql_catalog_stream() -> AsyncGenerator[str, None]:
            async with catalog_direct_db_session(int(db_connection_id)) as (
                stream_db,
                stream_conn,
            ):
                async for event in stream_sql_catalog_chat_events(
                    query=query,
                    connection=stream_conn,
                    catalog_snapshot=catalog_snapshot,
                    catalog_pins=catalog_pins,
                    chat_history=chat_history or [],
                    db_session_id=db_session_id,
                    db=stream_db,
                    effective_tables=scope_tables or None,
                ):
                    yield event

        return StreamingResponse(
            _stream_with_heartbeat(
                _sql_catalog_stream(),
                heartbeat_seconds=_sse_heartbeat_seconds(),
                stream_id=thread_id,
            ),
            media_type="text/event-stream",
            headers={
                "X-Accel-Buffering": "no",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
            },
        )

    if is_skip:
        skip_response = "Sure, go ahead! What would you like to ask?"
        await drop_thread_checkpoint(graph, config)
        skip_message_id = await persist_assistant_turn(
            session_id_int=db_session_id,
            content=skip_response,
            sql_query=None,
            chart_data=None,
            db=db,
        )

        async def _skip_stream() -> AsyncGenerator[str, None]:
            import json as _json

            yield f"data: {_json.dumps({'type': 'token', 'content': skip_response})}\n\n"
            skip_step = build_terminal_agent_step(
                content=skip_response,
                response_type="answer",
                payload={
                    "content": skip_response,
                    "response": skip_response,
                    "response_type": "answer",
                    "sql_query": "",
                    "query_result": [],
                    "claim_verification": {},
                },
                session_id=db_session_id,
                message_id=skip_message_id,
            )
            yield f"data: {_json.dumps(skip_step)}\n\n"
            skip_complete = build_complete_event(
                session_id=db_session_id,
                message_id=skip_message_id,
            )
            yield f"data: {_json.dumps(skip_complete)}\n\n"

        return StreamingResponse(
            _skip_stream(),
            media_type="text/event-stream",
            headers={
                "X-Accel-Buffering": "no",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
            },
        )

    social_text = str(body.resume_answer or query or "")
    if is_social_reply(query) or is_social_reply(social_text):
        await drop_thread_checkpoint(graph, config)
        social_message_id = await persist_assistant_turn(
            session_id_int=db_session_id,
            content=SOCIAL_REPLY_TEXT,
            sql_query=None,
            chart_data=None,
            db=db,
        )

        async def _social_stream() -> AsyncGenerator[str, None]:
            import json as _json

            yield f"data: {_json.dumps({'type': 'token', 'content': SOCIAL_REPLY_TEXT})}\n\n"
            social_step = build_terminal_agent_step(
                content=SOCIAL_REPLY_TEXT,
                response_type="answer",
                payload={
                    "content": SOCIAL_REPLY_TEXT,
                    "response": SOCIAL_REPLY_TEXT,
                    "response_type": "answer",
                    "sql_query": "",
                    "query_result": [],
                    "claim_verification": {},
                },
                session_id=db_session_id,
                message_id=social_message_id,
            )
            yield f"data: {_json.dumps(social_step)}\n\n"
            social_complete = build_complete_event(
                session_id=db_session_id,
                message_id=social_message_id,
            )
            yield f"data: {_json.dumps(social_complete)}\n\n"

        return StreamingResponse(
            _social_stream(),
            media_type="text/event-stream",
            headers={
                "X-Accel-Buffering": "no",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
            },
        )

    user_name = (
        getattr(current_user, "name", "")
        or getattr(current_user, "username", "")
        or ""
    ).strip()
    user_localtime = request.headers.get("X-User-Localtime", "")
    user_tz = request.headers.get("X-User-Timezone", "UTC")

    if is_resume:
        graph_input: Any = Command(resume=body.resume_answer)
    else:
        initial_state: SimpleNLSQLState = {
            "query": query,
            "connection_id": connection_id,
            "connection_error": connection_error,
            "company_code": company_code,
            "user_id": user_id,
            "user_name": user_name,
            "user_localtime": user_localtime,
            "user_tz": user_tz,
            "db_session_id": db_session_id,
            "chat_history": chat_history or [],
            "sql_only": body.sql_only or False,
            "run_sql": (body.run_sql or "").strip() or None,
            "effective_tables": effective_tables,
            "available_tables": catalog_tables or effective_tables,
            "sql_dialect": sql_dialect,
            "db_type": db_type,
            "skip_join_guardrail": False,
            **_fresh_query_reset_fields(),
            **catalog_pins,
        }
        graph_input = initial_state

    log_chat_history_debug(
        db_session_id,
        "Starting simple NL-SQL stream",
        {
            "query": query,
            "session_id": db_session_id,
            "thread_id": thread_id,
            "connection_id": connection_id,
            "effective_tables": len(effective_tables),
            "is_resume": is_resume,
        },
    )

    async def event_generator() -> AsyncGenerator[str, None]:
        flow_log = start_flow_log(
            query=query,
            connection_id=connection_id,
            session_id=db_session_id,
            thread_id=thread_id,
            company_code=company_code,
            effective_tables=effective_tables,
            is_resume=is_resume,
        )
        async for event in stream_graph_events(
            graph,
            graph_input,
            config=config,
            user_id=int(user_id) if user_id.isdigit() else 0,
            connection_id=conn_id_int,
            db_session_id=db_session_id,
            db=db,
            flow_log=flow_log,
        ):
            yield event

    return StreamingResponse(
        _stream_with_heartbeat(
            event_generator(),
            heartbeat_seconds=_sse_heartbeat_seconds(),
            stream_id=thread_id,
        ),
        media_type="text/event-stream",
        headers={
            "X-Accel-Buffering": "no",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )
