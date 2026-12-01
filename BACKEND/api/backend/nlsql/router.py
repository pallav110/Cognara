import asyncio
import inspect
from contextlib import suppress
import logging
import os
import time
from typing import Any, Optional, Union, AsyncGenerator

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from langgraph.types import Command

from config.database import get_db
from core.dependencies import get_current_user
from models import User, Connection
from utils.permissions import get_accessible_connection_or_raise
from utils.file_logging import safe_file_handler
from nlsql.agent_core.memory import ensure_session, persist_user_turn, persist_assistant_turn, load_chat_history, log_chat_history_debug
from nlsql.agent_core.tools import register_langchain_db
from services.agent_connection_utils import ensure_connection_pool_and_langchain_db
from nlsql.graph import NLSQL_GRAPH_RECURSION_LIMIT, get_graph
from nlsql.nodes.mini_explainer import SOCIAL_REPLY_TEXT, is_social_reply
from nlsql.checkpointer import ensure_checkpointer_setup
from nlsql.streaming import stream_graph_events
from nlsql.sse_contract import build_complete_event, build_terminal_agent_step
from nlsql.state import NLSQLState
from nlsql.nav_context import (
    ViewingContext,
    RecentViewItem,
    build_nav_context_block,
    coerce_recent_views,
    coerce_viewing_context,
)
from nlsql.fallback.catalog_handoff import direct_fallback_catalog_state
from nlsql.fallback.fresh_reset import fresh_query_fallback_defaults
from services.schema_cache import get_cached_table_names
from services.table_recommendation_service import ensure_effective_table_names

_log = logging.getLogger("nlsql.router")


async def drop_thread_checkpoint(graph, config: dict) -> None:
    """Abandon a paused interrupt so the next message is a new query, not a table name."""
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
        _log.info("[router] dropped checkpoint thread_id=%s", thread_id)
    except Exception as exc:
        _log.warning("[router] could not drop checkpoint thread_id=%s: %s", thread_id, exc)

# ---------------------------------------------------------------------------
# agent_logs.txt — file-based debug logger for the nlsql pipeline
# Writes to backend/agent_logs.txt (same file as nlsql.agent_core).
# ---------------------------------------------------------------------------
_log_path = os.path.join(os.path.dirname(__file__), "..", "agent_logs.txt")
_agent_log_handler = safe_file_handler(_log_path)

for _ln in (
    "nlsql.router",
    "nlsql.graph",
    "nlsql.streaming",
    "nlsql.nodes.mini_explainer",
    "nlsql.non_data_feedback.retrieval",
    "nlsql.agent_core.nodes.company_info_responder",
    "nlsql.supervisor.graph",
    "nlsql.supervisor.phase1_breakdown",
    "nlsql.supervisor.feedback_node",
    "nlsql.supervisor.grounding_node",
    "nlsql.supervisor.planner",
    "nlsql.supervisor.phase3_assembler",
    "nlsql.supervisor.phase4_context_validator",
    "nlsql.supervisor.phase5_sql_gen",
    "nlsql.post_graph.validator",
    "nlsql.post_graph.executer",
    "nlsql.post_graph.reflector",
    "nlsql.post_graph.synthesiser",
    "nlsql.post_graph.explainer",
    "nlsql.agent_core.kb_adapter",
    "nlsql.agent_core.nodes.context_assembler",
    "nlsql.feedback_retrieval",
    "services.session_memory",
    "routers.dashboard_ai",
):
    if _agent_log_handler is None:
        # The debug log file could not be opened (read-only dir, foreign
        # ownership, ...). Debug file logging is optional, so keep going.
        break
    _l = logging.getLogger(_ln)
    _l.setLevel(logging.DEBUG)
    if not any(isinstance(h, logging.FileHandler) and h.baseFilename == _agent_log_handler.baseFilename for h in _l.handlers):
        _l.addHandler(_agent_log_handler)

router = APIRouter(prefix="/new-nl-sql", tags=["new-nl-sql"])


class StreamRequest(BaseModel):
    query: str
    connection_id: Optional[str] = None
    group_id: Optional[str] = None
    session_id: Optional[str] = None
    resume_answer: Optional[Union[str, dict, list]] = None
    sql_only: Optional[bool] = False
    run_sql: Optional[str] = None
    viewing_context: Optional[ViewingContext] = None
    recent_views: Optional[list[RecentViewItem]] = None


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
    """Keep SSE connections active while LangGraph is between emitted events."""
    iterator = source.__aiter__()
    pending: asyncio.Task | None = None
    yield ": stream-open\n\n"
    try:
        pending = asyncio.create_task(iterator.__anext__())
        while True:
            completed, _ = await asyncio.wait(
                {pending},
                timeout=heartbeat_seconds,
            )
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


@router.post("/stream")
async def stream_query(
    body: StreamRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Stream NL-SQL query response via SSE.

    Fresh query: provide query + connection_id XOR group_id.
    Resumed query (after clarification interrupt): provide thread_id + resume_answer.
    """
    query = (body.query or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="query cannot be empty")

    connection_id = body.connection_id
    group_id_raw = getattr(body, "group_id", None)
    company_code = str(getattr(current_user, "company_id", "") or "")
    user_id = str(getattr(current_user, "id", "") or "")
    group_schema_card = None
    active_group_id = None

    try:
        conn_id_int = int(connection_id) if connection_id and str(connection_id).isdigit() else 0
    except (ValueError, TypeError):
        conn_id_int = 0

    try:
        group_id_int = int(group_id_raw) if group_id_raw and str(group_id_raw).isdigit() else 0
    except (ValueError, TypeError):
        group_id_int = 0

    if group_id_int > 0:
        from services.connection_groups.chat_binding import (
            _group_anchor_id,
            build_group_schema_card,
            ensure_group_session,
            list_accessible_member_connections,
            load_group_with_members,
        )

        group_obj = await load_group_with_members(
            db,
            group_id_int,
            user_id=int(user_id) if user_id.isdigit() else None,
        )
        # Membership is not a grant: a member whose access has been revoked
        # must not be queried, and must not appear in the schema card (which
        # becomes the Spice dataset list).
        member_connections = await list_accessible_member_connections(
            db, group_obj, current_user=current_user
        )
        if not member_connections:
            raise HTTPException(
                status_code=403,
                detail=(
                    "You no longer have access to any member of this connection group."
                ),
            )
        group_schema_card = await build_group_schema_card(
            db, group_obj, connections=member_connections
        )
        try:
            from services.spice_client import spice_enabled
            from services.connection_groups.spicepod import (
                annotate_schema_card_with_spice_names,
                spice_dataset_name,
            )

            if spice_enabled() and group_schema_card:
                catalog = []
                for member in group_schema_card.get("members") or []:
                    cid = int(member.get("connection_id") or 0)
                    tables = member.get("tables") or {}
                    if not isinstance(tables, dict):
                        continue
                    for table_name in tables.keys():
                        catalog.append(
                            {
                                "connection_id": cid,
                                "engine": member.get("engine"),
                                "table": str(table_name),
                                "spice_name": spice_dataset_name(cid, str(table_name)),
                            }
                        )
                group_schema_card = annotate_schema_card_with_spice_names(
                    group_schema_card, catalog
                )
        except Exception as spice_annotate_err:
            _log.warning("[router] spice schema-card annotate skipped: %s", spice_annotate_err)

        # Anchor is fallback only — grounding decides single vs multi-hop later.
        # It must come from the accessible members: the group's own anchor may
        # be a member the caller can no longer read.
        anchor = next(
            (c for c in member_connections if c.id == _group_anchor_id(group_obj)),
            None,
        ) or member_connections[0]
        connection_obj = await get_accessible_connection_or_raise(
            db,
            connection_id=int(anchor.id),
            current_user=current_user,
        )
        conn_id_int = connection_obj.id
        connection_id = str(conn_id_int)
        db_connection_id = conn_id_int
        active_group_id = group_obj.id
        group_member_ids = [int(c.id) for c in member_connections]

        chat_session = await ensure_group_session(
            user_id=int(user_id) if user_id.isdigit() else 0,
            company_code=company_code,
            group=group_obj,
            session_id=body.session_id,
            db=db,
            request_id=str(
                getattr(request.state, "request_id", "")
                or request.headers.get("x-request-id")
                or "-"
            ),
        )
        db_session_id = chat_session.id
    else:
        group_member_ids = []
        if conn_id_int <= 0:
            raise HTTPException(
                status_code=400,
                detail="A connection_id or group_id is required",
            )

        connection_obj = await get_accessible_connection_or_raise(
            db,
            connection_id=conn_id_int,
            current_user=current_user,
        )
        if str(getattr(connection_obj, "type", "") or "").lower() == "document":
            raise HTTPException(
                status_code=400,
                detail=(
                    "Document connections must use POST /connections/{id}/answer "
                    "instead of NL→SQL stream."
                ),
            )
        conn_id_int = connection_obj.id
        connection_id = str(conn_id_int)
        db_connection_id = conn_id_int

        # Validate the immutable conversation boundary before pool, KB, history, or graph work.
        chat_session = await ensure_session(
            user_id=int(user_id) if user_id.isdigit() else 0,
            company_code=company_code,
            connection=connection_obj,
            session_id=body.session_id,
            db=db,
            request_id=str(getattr(request.state, "request_id", "") or request.headers.get("x-request-id") or "-"),
        )
        db_session_id = chat_session.id

    db_type = str(getattr(connection_obj, "type", "") or "mysql").lower()

    # NOTE: remaining stream_query body continues below (pool setup, graph, etc.)
    _GROUP_SCHEMA_CARD = group_schema_card  # noqa: N806 — local marker for later state injection
    _ACTIVE_GROUP_ID = active_group_id
    _GROUP_MEMBER_IDS = group_member_ids

    connection_error: Optional[str] = None
    catalog_tables: list[str] = []
    effective_tables: list[str] = []
    sql_dialect = "mysql"
    langchain_db, conn_err = await ensure_connection_pool_and_langchain_db(
        connection_obj, db=db, user=current_user
    )
    # Group chat: if anchor (often Mongo primary) can't build a usable adapter,
    # fall through to a SQL-capable member before setting connection_error.
    if (
        not langchain_db
        and _GROUP_MEMBER_IDS
        and conn_err
    ):
        _SQL_ENGINES = {"mysql", "postgresql", "postgres"}
        for _mid in _GROUP_MEMBER_IDS:
            if int(_mid) == int(conn_id_int):
                continue
            try:
                _mconn = await get_accessible_connection_or_raise(
                    db, connection_id=int(_mid), current_user=current_user
                )
                if str(getattr(_mconn, "type", "") or "").lower() not in _SQL_ENGINES:
                    continue
                _mdb, _merr = await ensure_connection_pool_and_langchain_db(
                    _mconn, db=db, user=current_user
                )
                if _mdb:
                    _log.info(
                        "[router] group anchor pool failed (%s); re-anchored to connection_id=%s",
                        conn_err,
                        _mid,
                    )
                    langchain_db = _mdb
                    conn_err = None
                    connection_obj = _mconn
                    conn_id_int = int(_mconn.id)
                    connection_id = str(conn_id_int)
                    db_connection_id = conn_id_int
                    break
                if _merr:
                    _log.warning(
                        "[router] group re-anchor candidate failed connection_id=%s: %s",
                        _mid,
                        _merr,
                    )
            except Exception as exc:
                _log.warning(
                    "[router] group re-anchor attempt failed connection_id=%s: %s",
                    _mid,
                    exc,
                )
    if langchain_db:
        register_langchain_db(conn_id_int, langchain_db)
        sql_dialect = str(getattr(langchain_db, "dialect", "mysql") or "mysql").lower()
        db_type = str(getattr(connection_obj, "type", sql_dialect) or sql_dialect).lower()
        try:
            raw_tables = await get_cached_table_names(conn_id_int, langchain_db, current_user.id)
            catalog_tables = [str(t) for t in raw_tables if str(t).strip()]
            effective_tables = await ensure_effective_table_names(
                db,
                user=current_user,
                connection=connection_obj,
                available_table_names=raw_tables,
            )
        except Exception as exc:
            _log.warning("[router] could not resolve table scopes: %s", exc)
    elif conn_err:
        _log.warning("[router] connection pool setup failed: %s — retrying once", conn_err)
        langchain_db, conn_err = await ensure_connection_pool_and_langchain_db(
            connection_obj, db=db, user=current_user
        )
        if langchain_db:
            register_langchain_db(conn_id_int, langchain_db)
            sql_dialect = str(getattr(langchain_db, "dialect", "mysql") or "mysql").lower()
            db_type = str(getattr(connection_obj, "type", sql_dialect) or sql_dialect).lower()
            try:
                raw_tables = await get_cached_table_names(
                    conn_id_int, langchain_db, current_user.id
                )
                catalog_tables = [str(t) for t in raw_tables if str(t).strip()]
                effective_tables = await ensure_effective_table_names(
                    db,
                    user=current_user,
                    connection=connection_obj,
                    available_table_names=raw_tables,
                )
            except Exception as exc:
                _log.warning("[router] could not resolve table scopes after retry: %s", exc)
        elif conn_err:
            _log.warning("[router] connection pool setup failed after retry: %s", conn_err)
            connection_error = conn_err

    # Warm pools for other group members (lazy-safe; hop executer needs them).
    if _GROUP_MEMBER_IDS:
        for _mid in _GROUP_MEMBER_IDS:
            if int(_mid) == int(conn_id_int):
                continue
            try:
                _mconn = await get_accessible_connection_or_raise(
                    db, connection_id=int(_mid), current_user=current_user
                )
                _mdb, _merr = await ensure_connection_pool_and_langchain_db(
                    _mconn, db=db, user=current_user
                )
                if _mdb:
                    register_langchain_db(int(_mid), _mdb)
                elif _merr:
                    _log.warning("[router] group member pool warm failed connection_id=%s: %s", _mid, _merr)
            except Exception as exc:
                _log.warning("[router] group member warm failed connection_id=%s: %s", _mid, exc)

    if conn_id_int > 0 and company_code:
        try:
            from nlsql.agent_core.kb_adapter import get_kb_collection_names
            _kb_collections = get_kb_collection_names(company_code, conn_id_int)
            if _kb_collections:
                _log.info(
                    "[router] Qdrant collections company=%s connection_id=%s: %s",
                    company_code, conn_id_int, _kb_collections,
                )
        except Exception as exc:
            _log.warning("[router] could not resolve Qdrant collection names: %s", exc)

    catalog_readiness = None
    catalog_snapshot = None
    catalog_pins: dict[str, Any] = {}
    metakb_scope_tables = catalog_tables if catalog_tables else effective_tables
    if conn_id_int > 0 and company_code:
        try:
            from simple_nlsql.catalog_resolve import (
                catalog_unavailable_message,
                resolve_catalog_context,
            )

            catalog_readiness, catalog_snapshot, catalog_pins = await resolve_catalog_context(
                db,
                company_code=company_code,
                connection_id=conn_id_int,
                effective_tables=metakb_scope_tables,
                blocked_message=catalog_unavailable_message(db_type),
            )
            _log.info(
                "[router] MetaKB catalog resolved source=%s catalog_id=%s generation=%s tables=%d",
                catalog_pins.get("catalog_source"),
                catalog_pins.get("metakb_catalog_id"),
                catalog_pins.get("metakb_generation"),
                len(metakb_scope_tables),
            )
        except Exception as exc:
            _log.warning(
                "[router] MetaKB catalog resolve failed connection=%s: %s",
                conn_id_int,
                exc,
            )

    log_chat_history_debug(
        db_session_id,
        "Received user query",
        {
            "query": query,
            "session_id": db_session_id,
            "conversation_id": thread_id if 'thread_id' in locals() else "",
            "request_session_id": body.session_id,
            "resume_answer_present": bool(body.resume_answer),
            "context_id": id(db),
        },
    )

    chat_history = await load_chat_history(db_session_id, db)

    thread_id = f"sess_{db_session_id}"

    # Ensure Redis checkpoint is ready before the first run (#2). Built early
    # (rather than after skip detection) because the resume/fresh guard below
    # needs graph.get_state(config) to check for a genuinely pending interrupt.
    await ensure_checkpointer_setup()
    graph = get_graph()
    # db passed via config (non-serializable → never in graph state). meta_agent's
    # company-info branch reads it for org profile lookups (#12).
    config = {
        "recursion_limit": NLSQL_GRAPH_RECURSION_LIMIT,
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

    # ── Skip detection — fires for BOTH fresh queries AND resume answers ──────
    # "skip" is a reserved keyword. It means: abandon current query, start fresh.
    # Two cases:
    #   1. Fresh query: user typed "skip" as a standalone message
    #   2. Resume:      user typed "skip" as the answer to a clarification interrupt
    # Both are caught here BEFORE is_resume is evaluated.
    _resume_is_skip = str(body.resume_answer or "").strip().lower() == "skip"
    _query_is_skip  = query.lower() == "skip"
    is_skip = _query_is_skip or _resume_is_skip

    _log.info(
        "[router] ── INCOMING ── query=%r resume_answer=%r thread_id=%s "
        "session_id=%s is_skip=%s _query_is_skip=%s _resume_is_skip=%s",
        query[:80], str(body.resume_answer or "")[:40], thread_id,
        body.session_id, is_skip, _query_is_skip, _resume_is_skip,
    )

    is_resume = bool(body.resume_answer) and not is_skip

    # ── Guard: resume_answer alone is not ground truth ─────────────────────
    # A client-supplied flag saying "this is a resume" does not mean the graph
    # actually has a pending interrupt for this thread (stale flag, retried
    # request, prior turn errored out without pausing, etc.). The checkpoint
    # itself is the only source of truth. If there's no pending interrupt,
    # treat the incoming text as a brand-new query instead of feeding it into
    # Command(resume=...), where it would be silently applied as an answer to
    # whatever (possibly unrelated) question the graph last asked.
    if is_resume:
        try:
            snapshot = graph.get_state(config)
            has_pending_interrupt = any(
                getattr(task, "interrupts", None)
                for task in (getattr(snapshot, "tasks", None) or [])
            )
        except Exception as e:
            _log.warning(
                "[router] pending-interrupt check failed for thread_id=%s, "
                "treating as fresh query: %s", thread_id, e,
            )
            has_pending_interrupt = False

        if not has_pending_interrupt:
            _log.warning(
                "[router] resume_answer=%r received but no pending interrupt found "
                "for thread_id=%s — downgrading to fresh query",
                str(body.resume_answer or "")[:80], thread_id,
            )
            query = str(body.resume_answer or "").strip() or query
            is_resume = False

    _log.info(
        "[router] is_resume=%s is_skip=%s db_session_id=%s user_id=%s",
        is_resume, is_skip, db_session_id, user_id,
    )

    # Only persist the user turn on fresh queries — resumes continue an existing
    # thread so the original query is already in the DB from the first request.
    if not is_resume:
        _log.info("[router] persisting user turn: query=%r session=%s", query[:80], db_session_id)
        await persist_user_turn(
            session_id_int=db_session_id,
            query="skip" if is_skip else query,
            connection_id=db_connection_id,
            db=db,
        )

    # ── Skip intercept ────────────────────────────────────────────────────────
    # Fires for both fresh "skip" queries AND "skip" resume answers.
    # Abandoned query context is cleared — next query starts fresh.
    if is_skip:
        log_chat_history_debug(
            db_session_id,
            "Early return detected",
            {
                "location": "nlsql.router.stream_query",
                "reason": "skip intercept before graph execution",
                "query": query,
                "session_id": db_session_id,
                "conversation_id": thread_id,
            },
        )
        _log.info(
            "[router] ── SKIP INTERCEPTED ── query=%r resume_answer=%r "
            "session=%s thread_id=%s — returning skip response, graph not run",
            query[:80], str(body.resume_answer or "")[:40], db_session_id, thread_id,
        )
        skip_response = "Sure, go ahead! What would you like to ask?"
        await drop_thread_checkpoint(graph, config)
        skip_message_id = await persist_assistant_turn(
            session_id_int=db_session_id,
            content=skip_response,
            sql_query=None,
            chart_data=None,
            db=db,
        )
        _log.info("[router] skip response persisted to DB session=%s", db_session_id)

        async def _skip_stream() -> AsyncGenerator[str, None]:
            import json as _json
            _log.info("[router/_skip_stream] streaming skip response")
            yield f"data: {_json.dumps({'type': 'token', 'content': skip_response})}\n\n"
            step_event = build_terminal_agent_step(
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
            yield f"data: {_json.dumps(step_event)}\n\n"
            complete_event = build_complete_event(
                session_id=db_session_id,
                message_id=skip_message_id,
            )
            yield f"data: {_json.dumps(complete_event)}\n\n"

        return StreamingResponse(
            _skip_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    user_name = (
        getattr(current_user, "name", "")
        or getattr(current_user, "username", "")
        or ""
    ).strip()
    user_localtime = request.headers.get("X-User-Localtime", "")
    user_tz = request.headers.get("X-User-Timezone", "UTC")

    use_full_nlsql_graph = False
    nlsql_ready = False
    mongo_turn_route: str | None = None
    if (
        not is_resume
        and not is_skip
        and company_code
        and conn_id_int > 0
        and not (body.run_sql or "").strip()
    ):
        from simple_nlsql.chat_routing import (
            is_mongo_db_type,
            resolve_mongo_turn_route,
            should_use_full_nlsql_graph,
        )

        if is_mongo_db_type(str(db_type or "")):
            mongo_turn_route, _chat_route_meta = await resolve_mongo_turn_route(
                db,
                company_code=company_code,
                connection_id=conn_id_int,
                query=query,
                db_type=str(db_type or ""),
            )
            nlsql_ready = bool(_chat_route_meta.get("nlsql_ready"))
        else:
            use_full_nlsql_graph, _chat_route_meta = await should_use_full_nlsql_graph(
                db,
                company_code=company_code,
                connection_id=conn_id_int,
                query=query,
                db_type=str(db_type or ""),
            )
            nlsql_ready = bool(_chat_route_meta.get("nlsql_ready"))
            if use_full_nlsql_graph:
                _log.info(
                    "[router] governed KB ready + embeddings available — full NL-SQL graph "
                    "connection=%s",
                    conn_id_int,
                )

    if (
        not is_resume
        and not is_skip
        and not use_full_nlsql_graph
        and mongo_turn_route in {"mongo_kb", "mongo_jev"}
        and not (body.run_sql or "").strip()
        and connection_obj is not None
        and not connection_error
    ):
        from simple_nlsql.mongo.stream import (
            stream_mongo_chat_events,
            stream_mongo_jev_chat_events,
        )
        from simple_nlsql.stream_session import catalog_direct_db_session

        _log.info(
            "[router] mongo turn route=%s connection=%s",
            mongo_turn_route,
            conn_id_int,
        )

        async def _mongo_stream() -> AsyncGenerator[str, None]:
            async with catalog_direct_db_session(conn_id_int) as (stream_db, stream_conn):
                if mongo_turn_route == "mongo_jev":
                    async for event in stream_mongo_jev_chat_events(
                        query=query,
                        connection=stream_conn,
                        chat_history=chat_history or [],
                        db_session_id=db_session_id,
                        db=stream_db,
                        company_code=company_code,
                        user_tz=user_tz,
                        user_localtime=user_localtime,
                        user_name=user_name,
                    ):
                        yield event
                else:
                    async for event in stream_mongo_chat_events(
                        query=query,
                        connection=stream_conn,
                        catalog_snapshot=catalog_snapshot,
                        catalog_pins=catalog_pins,
                        chat_history=chat_history or [],
                        db_session_id=db_session_id,
                        db=stream_db,
                        user_tz=user_tz,
                        user_localtime=user_localtime,
                        user_name=user_name,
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
            async with catalog_direct_db_session(conn_id_int) as (stream_db, stream_conn):
                async for event in stream_sql_catalog_chat_events(
                    query=query,
                    connection=stream_conn,
                    catalog_snapshot=catalog_snapshot,
                    catalog_pins=catalog_pins,
                    chat_history=chat_history or [],
                    db_session_id=db_session_id,
                    db=stream_db,
                    effective_tables=scope_tables or None,
                    user_name=user_name,
                    user_tz=user_tz,
                    user_localtime=user_localtime,
                ):
                    yield event

        _log.info(
            "[router] sql catalog-direct path connection=%s tables_scope=%d",
            conn_id_int,
            len(scope_tables or []),
        )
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

    # Thanks / got-it must never resume a data interrupt or reuse last SQL rows.
    social_text = str(body.resume_answer or query or "")
    if is_social_reply(query) or is_social_reply(social_text):
        _log.info(
            "[router] ── SOCIAL REPLY INTERCEPTED ── query=%r resume_answer=%r "
            "session=%s — graph not run",
            query[:80], str(body.resume_answer or "")[:40], db_session_id,
        )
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
            step_event = build_terminal_agent_step(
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
            yield f"data: {_json.dumps(step_event)}\n\n"
            complete_event = build_complete_event(
                session_id=db_session_id,
                message_id=social_message_id,
            )
            yield f"data: {_json.dumps(complete_event)}\n\n"

        return StreamingResponse(
            _social_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ── KB readiness gate (fresh analytical queries only) ───────────────────
    direct_simple_nlsql_fallback = False
    direct_fallback_reason = ""
    if not is_resume and company_code and conn_id_int > 0:
        try:
            from knowledge_base.governance.readiness_service import (
                build_readiness_user_message,
                answer_authority_for_query,
                classify_query_needs_analytics_lite,
                compute_connection_readiness,
                gate_nlsql_allowed,
            )
            from nlsql.fallback.readiness_bypass import should_direct_simple_nlsql_fallback
            readiness = await compute_connection_readiness(
                db,
                company_code=company_code,
                connection_id=conn_id_int,
            )
            needs_analytics = await classify_query_needs_analytics_lite(query)
            provisional_answer_authority = answer_authority_for_query(
                readiness,
                needs_analytics=needs_analytics,
            )
            allowed, block_reasons = gate_nlsql_allowed(
                readiness, needs_analytics=needs_analytics,
            )
            spice_group_federation = False
            if _ACTIVE_GROUP_ID:
                try:
                    from services.spice_client import spice_enabled as _spice_on

                    spice_group_federation = bool(_spice_on())
                except Exception:
                    spice_group_federation = False
            fallback_reasons: list[str] = []
            if not allowed:
                fallback_reasons = (
                    list(block_reasons)
                    or list(readiness.blocking_reasons or [])
                    or ["NOT_READY"]
                )
            _catalog_gate_kwargs = {
                "db_type": db_type,
                "catalog_pins": catalog_pins,
                "connection_error": connection_error,
                "connection_obj": connection_obj,
                "run_sql": (body.run_sql or "").strip(),
                "is_resume": is_resume,
                "is_skip": is_skip,
                "use_full_nlsql_graph": use_full_nlsql_graph,
            }
            if should_direct_simple_nlsql_fallback(
                readiness,
                block_reasons=fallback_reasons,
                catalog_pins=catalog_pins,
                company_code=company_code,
                connection_id=conn_id_int,
                spice_group_federation=spice_group_federation,
            ):
                direct_simple_nlsql_fallback = True
                direct_fallback_reason = "kb_unpublished"
                provisional_answer_authority = "provisional_schema"
                _log.info(
                    "[router] KB not ready — routing to Jev-Luna fallback "
                    "(connection=%s reasons=%s tables=%d allowed=%s)",
                    conn_id_int,
                    fallback_reasons or block_reasons,
                    len(effective_tables),
                    allowed,
                )
            elif spice_group_federation and not allowed:
                # Federated Spice groups use group_schema_card + Spice SQL — do not
                # block on per-anchor KB publish state or send to MySQL-only explorer.
                allowed = True
                provisional_answer_authority = "provisional_schema"
                _log.info(
                    "[router] Spice group_id=%s — bypass KB readiness CTA "
                    "(reasons=%s); using governed/Spice path",
                    _ACTIVE_GROUP_ID,
                    fallback_reasons or block_reasons,
                )
            elif not effective_tables and not allowed:
                _log.warning(
                    "[router] KB not ready but fallback not enabled "
                    "(connection=%s reasons=%s mode may be off)",
                    conn_id_int,
                    block_reasons,
                )
            if not allowed and not direct_simple_nlsql_fallback:
                from knowledge_base.governance.readiness_service import (
                    build_readiness_stream_payload,
                    should_bypass_readiness_via_catalog_direct,
                )
                from simple_nlsql.stream_session import catalog_direct_streaming_response

                if should_bypass_readiness_via_catalog_direct(
                    allowed=allowed,
                    direct_simple_nlsql_fallback=direct_simple_nlsql_fallback,
                    block_reasons=list(block_reasons),
                    catalog_snapshot=catalog_snapshot,
                    **_catalog_gate_kwargs,
                ):
                    _log.info(
                        "[router] readiness bypass — catalog-direct for connection=%s "
                        "reasons=%s",
                        conn_id_int,
                        block_reasons,
                    )
                    catalog_response = catalog_direct_streaming_response(
                        query=query,
                        db_type=db_type,
                        catalog_snapshot=catalog_snapshot,
                        catalog_pins=catalog_pins,
                        connection_obj=connection_obj,
                        connection_error=connection_error,
                        conn_id_int=conn_id_int,
                        db_session_id=db_session_id,
                        db=db,
                        chat_history=chat_history,
                        user_name=user_name,
                        user_tz=user_tz,
                        user_localtime=user_localtime,
                        effective_tables=effective_tables,
                        metakb_scope_tables=metakb_scope_tables,
                        run_sql=(body.run_sql or "").strip(),
                        is_resume=is_resume,
                        is_skip=is_skip,
                        use_full_nlsql_graph=use_full_nlsql_graph,
                        thread_id=thread_id,
                        stream_with_heartbeat=_stream_with_heartbeat,
                        heartbeat_seconds=_sse_heartbeat_seconds(),
                    )
                    if catalog_response is not None:
                        return catalog_response

                msg = build_readiness_user_message(readiness)
                if block_reasons and not readiness.blocking_reasons:
                    readiness.blocking_reasons = list(block_reasons)
                    msg = build_readiness_user_message(readiness)
                _log.warning(
                    "[router] KB readiness gate blocked connection=%s reasons=%s "
                    "needs_analytics=%s readiness=%s",
                    conn_id_int,
                    block_reasons,
                    needs_analytics,
                    {
                        "schema_ready": readiness.schema_ready,
                        "analytics_ready": readiness.analytics_ready,
                        "join_ready": readiness.join_ready,
                        "vector_ready": readiness.vector_ready,
                    },
                )
                ready_message_id = await persist_assistant_turn(
                    session_id_int=db_session_id,
                    content=msg,
                    sql_query=None,
                    chart_data=None,
                    db=db,
                )
                stream_payload = build_readiness_stream_payload(
                    readiness,
                    msg=msg,
                    block_reasons=list(block_reasons),
                    connection_id=conn_id_int,
                    company_code=company_code,
                )

                async def _readiness_stream() -> AsyncGenerator[str, None]:
                    import json as _json

                    yield f"data: {_json.dumps({'type': 'token', 'content': msg})}\n\n"
                    step_event = build_terminal_agent_step(
                        content=msg,
                        response_type="answer",
                        payload=stream_payload,
                        session_id=db_session_id,
                        message_id=ready_message_id,
                    )
                    yield f"data: {_json.dumps(step_event)}\n\n"
                    complete_event = build_complete_event(
                        session_id=db_session_id,
                        message_id=ready_message_id,
                    )
                    yield f"data: {_json.dumps(complete_event)}\n\n"

                return StreamingResponse(
                    _readiness_stream(),
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
                )
        except Exception as exc:
            # Readiness is a safety boundary for fresh analytical requests.  A
            # transient application/metadata failure must not turn into an
            # ungoverned SQL attempt merely because the gate could not answer.
            _log.exception("[router] readiness gate unavailable; blocking analytical query")
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "KB_READINESS_UNAVAILABLE",
                    "message": (
                        "I cannot verify that governed knowledge is ready for this "
                        "connection right now. Please retry shortly."
                    ),
                    "connection_id": conn_id_int,
                },
            ) from exc
    else:
        provisional_answer_authority = "approved"

    _log.info("[router] user_name=%r user_tz=%r", user_name, user_tz)

    if is_resume:
        log_chat_history_debug(
            db_session_id,
            "Clarification response received",
            {
                "original_query": query,
                "clarification_answer": str(body.resume_answer or ""),
                "session_id": db_session_id,
                "conversation_id": thread_id,
                "context_id": id(db),
            },
        )
        _log.info(
            "[router] ── RESUME MODE ── thread_id=%s resume_answer=%r",
            thread_id, str(body.resume_answer or "")[:80],
        )
        graph_input = Command(resume=body.resume_answer)
    else:
        # Fresh query
        # Fresh query: reset all transient keys from the checkpointer
        _viewing = coerce_viewing_context(
            body.viewing_context.model_dump() if body.viewing_context else None
        )
        _recents = coerce_recent_views(
            [r.model_dump() for r in (body.recent_views or [])]
        )
        _nav_block = build_nav_context_block(_viewing, _recents)

        initial_state: NLSQLState = {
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
            "viewing_context": _viewing,
            "recent_views": _recents,
            "nav_context_block": _nav_block,
            "replan_count": 0,
            "sql_retry_count": 0,
            
            # --- Reset classification / intent state ---
            "intent_classification": {},
            "follow_up_type": "new",
            "meta_route": "",
            "structured_intent": {},
            "session_goal": "",
            "intent_needs_refresh": False,
            "intent_refresh_complete": False,
            "grounded_tables": [],

            # --- Reset feedback/hints state ---
            "hints": {},
            "early_sql": None,
            "feedback_decision": None,
            "feedback_examples": [],
            "feedback_rules": [],
            
            # --- Reset grounding state ---
            "join_conditions": [],
            "column_context": {},
            "grounding_conflict": {},
            "stale_hint": {},
            "transformed_queries": {},
            "runtime_metric_binding": {},
            "runtime_dimension_bindings": [],
            
            # --- Reset planner state ---
            "plan_approved": None,
            "planner_context": None,
            "planner_clarification_count": 0,
            "planner_clarification_notes": [],
            "planner_pending_clarification": {},
            "planner_pending_preview": {},
            "planner_asked_questions": [],
            "planner_reviewed_plan_fingerprint": None,
            
            # --- Reset investigation / checklist state ---
            "investigation_plan": {},
            "execution_checklist": [],
            "intermediate_tables": [],
            "join_planning_failed": False,
            
            # --- Reset agent results ---
            "schema_agent_result": {},
            "kb_agent_result": {},
            "feedback_agent_result": [],
            "merge_conflicts": [],
            "assembled_context": None,
            "context_gaps": [],
            "context_conflicts": [],
            "context_decision": None,
            "gap_fill_instructions": "",
            "phase4_pending_clarification": {},
            "clarification_pairs": [],
            
            # --- Reset SQL execution/post-graph state ---
            "generated_sql": "",
            "sql_explanation": "",
            "validation_passed": False,
            "validation_errors": [],
            "join_guardrail_blocked": False,
            "reflection_count": 0,
            "reflection_feedback": [],
            "reflection_decision": None,
            "query_result": [],
            "execution_error": None,
            "rows_count": 0,
            
            # --- Reset response state ---
            "response_type": "answer",
            "chart_spec": None,
            "final_response": "",
            "response_mode": "conversational",
            "answer_authority": provisional_answer_authority,
            
            # --- Reset modifier and meta agent states ---
            "prior_sql":             next(
                (
                    (t.get("_sql") or t.get("generated_sql") or "").strip()
                    for t in reversed(chat_history or [])
                    if t.get("role") == "assistant"
                    and (t.get("_sql") or t.get("generated_sql") or "").strip()
                ),
                "",
            ),
            "force_answer":          False,
            "recovery_attempt":      0,
            "recovery_note":         "",
            "recovery_tried":        [],
            "recovery_base_query":   "",
            "follow_ups":            [],
            "modification_type":     "cosmetic",
            "extracted_rule":        "",
            "learning_type":         "",

            # --- Reset clarification/pending fields ---
            # Note: mini_explainer_pending_clarification and mini_explainer_pending_intent_clarification
            # were previously not reset here — closing that staleness gap.
            "mini_explainer_pending_clarification":        None,
            "mini_explainer_pending_intent_clarification": None,
            # pending_open_question: EXCEPTION — if the last assistant turn in chat_history
            # carried one, we carry it forward (not reset) so mini_explainer_node can
            # evaluate whether the new query answers it.
            "pending_open_question": None,  # default; may be overridden below

            **fresh_query_fallback_defaults(
                effective_tables=effective_tables,
                available_tables=catalog_tables,
                db_type=db_type,
                sql_dialect=sql_dialect,
            ),
            **(
                direct_fallback_catalog_state(
                    catalog_pins,
                    direct_fallback_reason=direct_fallback_reason,
                )
                if direct_simple_nlsql_fallback
                else catalog_pins
            ),
            "direct_simple_nlsql_fallback": direct_simple_nlsql_fallback,
            "direct_fallback_reason": direct_fallback_reason,
        }
        if _ACTIVE_GROUP_ID:
            initial_state["group_id"] = _ACTIVE_GROUP_ID
            initial_state["group_schema_card"] = _GROUP_SCHEMA_CARD
            initial_state["group_member_connection_ids"] = list(_GROUP_MEMBER_IDS or [])
        if direct_simple_nlsql_fallback and direct_fallback_reason == "kb_unpublished":
            initial_state.update(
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
                    "answer_authority": "provisional_schema",
                    "final_response": "",
                    "schema_explorer_blocked": False,
                    "schema_explorer_blocked_message": "",
                }
            )
        # ── Carry pending_open_question forward from the last assistant turn ──────
        # This is the one field that must survive the fresh-query boundary: the explainer
        # set it in the previous response, and we need it in this turn's classifier call.
        _last_assistant_poq = None
        for _turn in reversed(chat_history or []):
            if _turn.get("role") == "assistant":
                _poq = _turn.get("pending_open_question")
                if isinstance(_poq, dict) and _poq.get("question"):
                    _last_assistant_poq = _poq
                break
        if _last_assistant_poq:
            initial_state["pending_open_question"] = _last_assistant_poq
            _log.info(
                "[router] carrying pending_open_question forward from last assistant turn: question=%r",
                (_last_assistant_poq.get("question") or "")[:120],
            )

        graph_input = initial_state
        log_chat_history_debug(
            db_session_id,
            "About to generate SQL",
            {
                "original_query": query,
                "clarification_history": [],
                "session_id": db_session_id,
                "conversation_id": thread_id,
                "state_id": id(initial_state),
                "context_id": id(db),
            },
        )
        _log.info(
            "[router] ── FRESH QUERY ── query=%r session=%s thread_id=%s "
            "chat_history_turns=%d user_name=%r",
            query[:80], db_session_id, thread_id, len(chat_history or []), user_name,
        )

    async def event_stream() -> AsyncGenerator[str, None]:
        source = stream_graph_events(
            graph=graph,
            graph_input=graph_input,
            config=config,
            user_id=int(user_id) if user_id.isdigit() else 0,
            connection_id=conn_id_int,
            db_session_id=db_session_id,
            db=db,
        )
        async for event in _stream_with_heartbeat(
            source,
            heartbeat_seconds=_sse_heartbeat_seconds(),
            stream_id=thread_id,
        ):
            yield event

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


# ── Debug endpoint: run phase1 + feedback in isolation ───────────────────────

class DebugPhase1FeedbackRequest(BaseModel):
    query: str
    connection_id: str
    company_code: Optional[str] = None  # defaults to current_user.company_id


class DebugPipelineRequest(BaseModel):
    query: str
    connection_id: str
    company_code: Optional[str] = None


class DebugPipelineResponse(BaseModel):
    query: str
    connection_id: str
    company_code: str
    steps: list  # list[_StepResult] — defined after _StepResult


class _StepResult(BaseModel):
    node: str
    input: dict[str, Any]
    output: dict[str, Any]
    elapsed_s: float
    error: Optional[str] = None


class DebugPhase1FeedbackResponse(BaseModel):
    query: str
    connection_id: str
    company_code: str
    steps: list[_StepResult]


async def _noop_event(name, payload=None):
    pass


@router.post("/debug/phase1-feedback", response_model=DebugPhase1FeedbackResponse)
async def debug_phase1_feedback(
    body: DebugPhase1FeedbackRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Run phase1_breakdown_node then feedback_node in isolation.
    Returns the input and output of each step as JSON.
    """
    from unittest.mock import patch as _patch

    company_code = body.company_code or str(getattr(current_user, "company_id", "") or "")
    query = (body.query or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="query cannot be empty")

    # Register langchain_db so grounding_node gets available_tables (same as stream_query)
    try:
        conn_id_int = int(body.connection_id) if str(body.connection_id).isdigit() else 0
        connection_obj = await get_accessible_connection_or_raise(
            db,
            connection_id=conn_id_int,
            current_user=current_user,
        )
        langchain_db, conn_err = await ensure_connection_pool_and_langchain_db(
            connection_obj, db=db, user=current_user
        )
        if langchain_db:
            register_langchain_db(conn_id_int, langchain_db)
        elif conn_err:
            _log.warning("[debug/phase1-feedback] connection pool setup failed: %s", conn_err)
    except HTTPException:
        raise
    except Exception as e:
        _log.warning("[debug/phase1-feedback] connection setup error: %s", e)

    base_state: dict[str, Any] = {
        "query":                 query,
        "connection_id":         body.connection_id,
        "company_code":          company_code,
        "user_id":               str(getattr(current_user, "id", "") or ""),
        "chat_history":          [],
        "gap_fill_instructions": "",
        "replan_count":          0,
        "sql_retry_count":       0,
        "reflection_count":      0,
        "structured_intent":     {},
        "grounded_tables":       [],
        "available_tables":      [],
        "hints":                 {},
        "early_sql":             "",
        "feedback_decision":     "",
        "feedback_examples":     [],
        "feedback_rules":        [],
        "join_conditions":              [],
        "column_context":              {},
        "grounding_conflict":          None,
        "stale_hint":                  None,
        "transformed_queries":         {},
        "investigation_plan":          {},
        "execution_checklist":         [],
        "planner_context":             {},
        "plan_approved":               False,
        "planner_clarification_count":      0,
        "planner_clarification_notes":      [],
        "planner_pending_clarification":    None,
        "planner_pending_preview":          None,
        "planner_asked_questions":          [],
        "planner_reviewed_plan_fingerprint": "",
        "join_planning_failed": False,
        "join_guardrail_blocked": False,
        "validation_passed": False,
        "validation_errors": [],
    }

    steps: list[_StepResult] = []

    import nlsql.supervisor.phase1_breakdown as _p1_mod
    import nlsql.supervisor.feedback_node as _fb_mod
    import nlsql.supervisor.grounding_node as _gr_mod
    import nlsql.supervisor.clarification as _clar_mod
    import nlsql.supervisor.planner as _pl_mod

    def _noop_interrupt(payload=None):
        return {"approved": True}

    with (
        _patch.object(_p1_mod, "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_fb_mod, "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_gr_mod, "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_clar_mod, "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_clar_mod, "interrupt", side_effect=_noop_interrupt),
        _patch.object(_pl_mod, "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_pl_mod, "interrupt", side_effect=_noop_interrupt),
    ):

        # ── Step 1: phase1_breakdown ──────────────────────────────────────────
        from nlsql.supervisor.phase1_breakdown import phase1_breakdown_node

        p1_output: dict[str, Any] = {}
        p1_error: Optional[str] = None
        t0 = time.perf_counter()
        try:
            p1_output = await phase1_breakdown_node(base_state)
            base_state.update(p1_output)
        except Exception as e:
            p1_error = str(e)
            _log.error("[debug/phase1-feedback] phase1 failed: %s", e, exc_info=True)

        steps.append(_StepResult(
            node="phase1_breakdown_node",
            input=dict(base_state),
            output=p1_output,
            elapsed_s=round(time.perf_counter() - t0, 3),
            error=p1_error,
        ))

        # ── Step 2: feedback_node ─────────────────────────────────────────────
        fb_output: dict[str, Any] = {}
        fb_error: Optional[str] = None
        t1 = time.perf_counter()
        try:
            from nlsql.supervisor.feedback_node import feedback_node
            fb_output = await feedback_node(base_state)
            base_state.update(fb_output)
        except Exception as e:
            fb_error = str(e)
            _log.error("[debug/phase1-feedback] feedback_node failed: %s", e, exc_info=True)

        steps.append(_StepResult(
            node="feedback_node",
            input=dict(base_state),
            output=fb_output,
            elapsed_s=round(time.perf_counter() - t1, 3),
            error=fb_error,
        ))

        # ── Step 3: grounding_node (skipped when feedback set early_sql) ──────
        gr_output: dict[str, Any] = {}
        gr_error: Optional[str] = None
        t2 = time.perf_counter()
        if base_state.get("early_sql"):
            gr_output = {"skipped": "early_sql set by feedback_node — grounding not reached"}
        else:
            try:
                from nlsql.supervisor.grounding_node import grounding_node
                gr_output = await grounding_node(base_state)
                base_state.update(gr_output)
            except Exception as e:
                gr_error = str(e)
                _log.error("[debug/phase1-feedback] grounding_node failed: %s", e, exc_info=True)

        steps.append(_StepResult(
            node="grounding_node",
            input=dict(base_state),
            output=gr_output,
            elapsed_s=round(time.perf_counter() - t2, 3),
            error=gr_error,
        ))

        # ── Step 4: planner_node (skipped on early_sql or grounding conflict) ─
        pl_output: dict[str, Any] = {}
        pl_error: Optional[str] = None
        t3 = time.perf_counter()
        if base_state.get("early_sql"):
            pl_output = {"skipped": "early_sql set — planner not reached"}
        elif base_state.get("grounding_conflict") or base_state.get("stale_hint"):
            pl_output = {"skipped": "grounding returned conflict/stale interrupt — planner not reached"}
        else:
            try:
                from nlsql.supervisor.planner import planner_node
                pl_output = await planner_node(base_state)
                base_state.update(pl_output)
            except Exception as e:
                pl_error = str(e)
                _log.error("[debug/phase1-feedback] planner_node failed: %s", e, exc_info=True)

        steps.append(_StepResult(
            node="planner_node",
            input=dict(base_state),
            output=pl_output,
            elapsed_s=round(time.perf_counter() - t3, 3),
            error=pl_error,
        ))

    return DebugPhase1FeedbackResponse(
        query=query,
        connection_id=body.connection_id,
        company_code=company_code,
        steps=steps,
    )


# ── Debug endpoint: run phases 5-9 (phase2_parallel → explainer) ────────────

class DebugPhase5to9Request(BaseModel):
    query: str
    connection_id: str
    company_code: Optional[str] = None


class DebugPhase5to9Response(BaseModel):
    query: str
    connection_id: str
    company_code: str
    steps: list[_StepResult]


@router.post("/debug/phase5-9", response_model=DebugPhase5to9Response)
async def debug_phase5_to_9(
    body: DebugPhase5to9Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Run new/changed nodes and return input/output for each:
      1.  phase3_assembler_node         — context assembly (priority JSON)
      2.  phase4_context_validator_node — 3-way context/plan check
      3.  phase5_sql_gen_node           — SQL generation
      4.  validator_node                — post-graph SQL validation
      5.  executer_node                 — SQL execution
      6.  reflector_node                — result reflection
      7.  synthesiser_node              — chart spec synthesis
      8.  explainer_node                — final response generation

    Internally runs phases 1-4 + phase2_parallel to build state (not returned).
    Clarification interrupts are auto-answered with "proceed".
    """
    from unittest.mock import patch as _patch

    company_code = body.company_code or str(getattr(current_user, "company_id", "") or "")
    query = (body.query or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="query cannot be empty")

    try:
        conn_id_int = int(body.connection_id) if str(body.connection_id).isdigit() else 0
        connection_obj = await get_accessible_connection_or_raise(
            db,
            connection_id=conn_id_int,
            current_user=current_user,
        )
        langchain_db, conn_err = await ensure_connection_pool_and_langchain_db(
            connection_obj, db=db, user=current_user
        )
        if langchain_db:
            register_langchain_db(conn_id_int, langchain_db)
        elif conn_err:
            _log.warning("[debug/phase5-9] connection pool setup failed: %s", conn_err)
    except HTTPException:
        raise
    except Exception as e:
        _log.warning("[debug/phase5-9] connection setup error: %s", e)

    base_state: dict[str, Any] = {
        "query":                        query,
        "connection_id":                body.connection_id,
        "company_code":                 company_code,
        "user_id":                      str(getattr(current_user, "id", "") or ""),
        "chat_history":                 [],
        "gap_fill_instructions":        "",
        "replan_count":                 0,
        "sql_retry_count":              0,
        "reflection_count":             0,
        "structured_intent":            {},
        "grounded_tables":              [],
        "available_tables":             [],
        "hints":                        {},
        "early_sql":                    "",
        "feedback_decision":            "",
        "feedback_examples":            [],
        "feedback_rules":               [],
        "join_conditions":              [],
        "column_context":               {},
        "grounding_conflict":           None,
        "stale_hint":                   None,
        "transformed_queries":          {},
        "investigation_plan":           {},
        "execution_checklist":          [],
        "planner_context":              {},
        "plan_approved":                False,
        "planner_clarification_count":  0,
        "planner_clarification_notes":  [],
        "planner_pending_clarification":     None,
        "planner_pending_preview":           None,
        "planner_asked_questions":           [],
        "planner_reviewed_plan_fingerprint": "",
        "join_planning_failed":              False,
        "join_guardrail_blocked":            False,
        "validation_passed":                 False,
        "validation_errors":                 [],
    }

    steps: list[_StepResult] = []

    import nlsql.supervisor.phase1_breakdown as _p1_mod
    import nlsql.supervisor.feedback_node as _fb_mod
    import nlsql.supervisor.grounding_node as _gr_mod
    import nlsql.supervisor.clarification as _clar_mod
    import nlsql.supervisor.planner as _pl_mod
    import nlsql.supervisor.phase3_assembler as _p3_mod
    import nlsql.supervisor.phase4_context_validator as _p4_mod
    import nlsql.supervisor.phase5_sql_gen as _p5_mod
    import nlsql.post_graph.validator as _val_mod
    import nlsql.post_graph.executer as _exec_mod
    import nlsql.post_graph.reflector as _ref_mod
    import nlsql.post_graph.synthesiser as _syn_mod
    import nlsql.post_graph.explainer as _exp_mod

    def _noop_interrupt(payload=None):
        return {"approved": True}

    def _noop_clarification(**kwargs):
        return "proceed"

    async def _async_noop_clarification(**kwargs):
        return "proceed"

    with (
        _patch.object(_p1_mod,  "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_fb_mod,  "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_gr_mod,  "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_clar_mod,"adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_clar_mod,"interrupt",              side_effect=_noop_interrupt),
        _patch.object(_pl_mod,  "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_pl_mod,  "interrupt",              side_effect=_noop_interrupt),
        _patch.object(_p3_mod,  "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_p4_mod,  "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_p4_mod,  "request_clarification",  new=_async_noop_clarification),
        _patch.object(_p5_mod,  "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_val_mod, "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_exec_mod,"adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_ref_mod, "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_syn_mod, "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_exp_mod, "adispatch_custom_event", side_effect=_noop_event),
    ):
        # ── Internal phases 1-4: build state (not returned) ───────────────────
        for _node_fn, _node_name, _skip_key in [
            (None, "phase1_breakdown_node", None),
            (None, "feedback_node",         None),
            (None, "grounding_node",        "early_sql"),
            (None, "planner_node",          None),
        ]:
            pass  # populated below

        async def _run_internal(node_fn, skip_reason=None):
            if skip_reason:
                return
            try:
                out = await node_fn(base_state)
                base_state.update(out)
            except Exception as e:
                _log.warning("[debug/phase5-9] internal setup node failed: %s", e, exc_info=True)

        from nlsql.supervisor.phase1_breakdown import phase1_breakdown_node
        from nlsql.supervisor.feedback_node import feedback_node
        from nlsql.supervisor.grounding_node import grounding_node
        from nlsql.supervisor.planner import planner_node

        await _run_internal(phase1_breakdown_node)
        await _run_internal(feedback_node)
        if not base_state.get("early_sql"):
            await _run_internal(grounding_node)
        if not base_state.get("early_sql") and not base_state.get("grounding_conflict"):
            await _run_internal(planner_node)

        # ── Step 1 (shown): phase3_assembler_node ─────────────────────────────
        from nlsql.supervisor.phase3_assembler import phase3_assembler_node

        _input_snap = dict(base_state)
        p3_out: dict[str, Any] = {}
        p3_err: Optional[str] = None
        t0 = time.perf_counter()
        try:
            p3_out = await phase3_assembler_node(base_state)
            base_state.update(p3_out)
        except Exception as e:
            p3_err = str(e)
            _log.error("[debug/phase5-9] phase3_assembler failed: %s", e, exc_info=True)
        steps.append(_StepResult(node="phase3_assembler_node", input=_input_snap,
                                 output=p3_out, elapsed_s=round(time.perf_counter()-t0, 3), error=p3_err))

        # ── Step 2 (shown): phase4_context_validator_node ────────────────────
        from nlsql.supervisor.phase4_context_validator import phase4_context_validator_node

        _input_snap = dict(base_state)
        p4_out: dict[str, Any] = {}
        p4_err: Optional[str] = None
        t0 = time.perf_counter()
        try:
            p4_out = await phase4_context_validator_node(base_state)
            base_state.update(p4_out)
        except Exception as e:
            p4_err = str(e)
            _log.error("[debug/phase5-9] phase4_context_validator failed: %s", e, exc_info=True)
        steps.append(_StepResult(node="phase4_context_validator_node", input=_input_snap,
                                 output=p4_out, elapsed_s=round(time.perf_counter()-t0, 3), error=p4_err))

        # ── Step 3 (shown): phase5_sql_gen_node ──────────────────────────────
        from nlsql.supervisor.phase5_sql_gen import phase5_sql_gen_node

        _input_snap = dict(base_state)
        p5_out: dict[str, Any] = {}
        p5_err: Optional[str] = None
        t0 = time.perf_counter()
        try:
            p5_out = await phase5_sql_gen_node(base_state)
            base_state.update(p5_out)
        except Exception as e:
            p5_err = str(e)
            _log.error("[debug/phase5-9] phase5_sql_gen failed: %s", e, exc_info=True)
        steps.append(_StepResult(node="phase5_sql_gen_node", input=_input_snap,
                                 output=p5_out, elapsed_s=round(time.perf_counter()-t0, 3), error=p5_err))

        # ── Step 4 (shown): validator_node ────────────────
        from nlsql.post_graph.validator import validator_node

        _input_snap = dict(base_state)
        val_out: dict[str, Any] = {}
        val_err: Optional[str] = None
        t0 = time.perf_counter()
        try:
            val_out = await validator_node(base_state)
            base_state.update(val_out)
        except Exception as e:
            val_err = str(e)
            _log.error("[debug/phase5-9] validator_node failed: %s", e, exc_info=True)
        steps.append(_StepResult(node="validator_node", input=_input_snap,
                                 output=val_out, elapsed_s=round(time.perf_counter()-t0, 3), error=val_err))

        # ── Step 5 (shown): executer_node ───────────────────────────────────────
        from nlsql.post_graph.executer import executer_node

        _input_snap = dict(base_state)
        exec_out: dict[str, Any] = {}
        exec_err: Optional[str] = None
        t0 = time.perf_counter()
        if not base_state.get("validation_passed", False):
            exec_out = {"skipped": "validation_passed=False — SQL execution skipped"}
        elif not base_state.get("generated_sql"):
            exec_out = {"skipped": "no generated_sql — executer skipped"}
        else:
            try:
                exec_out = await executer_node(base_state)
                base_state.update(exec_out)
            except Exception as e:
                exec_err = str(e)
                _log.error("[debug/phase5-9] executer_node failed: %s", e, exc_info=True)
        steps.append(_StepResult(node="executer_node", input=_input_snap,
                                 output=exec_out, elapsed_s=round(time.perf_counter()-t0, 3), error=exec_err))

        # ── Step 6 (shown): reflector_node ──────────────────────────────────────
        from nlsql.post_graph.reflector import reflector_node

        _input_snap = dict(base_state)
        ref_out: dict[str, Any] = {}
        ref_err: Optional[str] = None
        t0 = time.perf_counter()
        try:
            ref_out = await reflector_node(base_state)
            base_state.update(ref_out)
        except Exception as e:
            ref_err = str(e)
            _log.error("[debug/phase5-9] reflector_node failed: %s", e, exc_info=True)
        steps.append(_StepResult(node="reflector_node", input=_input_snap,
                                 output=ref_out, elapsed_s=round(time.perf_counter()-t0, 3), error=ref_err))

        # ── Step 7 (shown): synthesiser_node ────────────────────────────────────
        from nlsql.post_graph.synthesiser import synthesiser_node

        _input_snap = dict(base_state)
        syn_out: dict[str, Any] = {}
        syn_err: Optional[str] = None
        t0 = time.perf_counter()
        try:
            syn_out = await synthesiser_node(base_state)
            base_state.update(syn_out)
        except Exception as e:
            syn_err = str(e)
            _log.error("[debug/phase5-9] synthesiser_node failed: %s", e, exc_info=True)
        steps.append(_StepResult(node="synthesiser_node", input=_input_snap,
                                 output=syn_out, elapsed_s=round(time.perf_counter()-t0, 3), error=syn_err))

        # ── Step 8 (shown): explainer_node ──────────────────────────────────────
        from nlsql.post_graph.explainer import explainer_node

        _input_snap = dict(base_state)
        exp_out: dict[str, Any] = {}
        exp_err: Optional[str] = None
        t0 = time.perf_counter()
        try:
            exp_out = await explainer_node(base_state)
            base_state.update(exp_out)
        except Exception as e:
            exp_err = str(e)
            _log.error("[debug/phase5-9] explainer_node failed: %s", e, exc_info=True)
        steps.append(_StepResult(node="explainer_node", input=_input_snap,
                                 output=exp_out, elapsed_s=round(time.perf_counter()-t0, 3), error=exp_err))

    return DebugPhase5to9Response(
        query=query,
        connection_id=body.connection_id,
        company_code=company_code,
        steps=steps,
    )


# ── Debug endpoint: full pipeline steps 1-13 ────────────────────────────────

@router.post("/debug/pipeline")
async def debug_full_pipeline(
    body: DebugPipelineRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Run the entire NL-SQL pipeline in isolation and return input/output for every node:
      1.  phase1_breakdown_node         — query intent breakdown
      2.  feedback_node                 — feedback rules + early SQL check
      3.  grounding_node                — table grounding
      4.  planner_node                  — KB tool selection + plan synthesis
      5.  phase3_assembler_node         — context assembly (priority JSON)
      6.  phase4_context_validator_node — 3-way context/plan compatibility check
      7.  phase5_sql_gen_node           — SQL generation
      8.  validator_node                — post-graph SQL validation
      9.  executer_node                 — SQL execution against the DB
      10. reflector_node                — result quality reflection
      11. synthesiser_node              — chart spec synthesis
      12. explainer_node                — final natural-language response

    Clarification interrupts are auto-answered with "proceed" so the debug run is non-interactive.
    Steps that are skipped (e.g. early_sql short-circuit, validation failure) return a
    {"skipped": "reason"} output with elapsed_s=0.
    """
    from unittest.mock import patch as _patch

    company_code = body.company_code or str(getattr(current_user, "company_id", "") or "")
    query = (body.query or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="query cannot be empty")

    try:
        conn_id_int = int(body.connection_id) if str(body.connection_id).isdigit() else 0
        connection_obj = await get_accessible_connection_or_raise(
            db,
            connection_id=conn_id_int,
            current_user=current_user,
        )
        langchain_db, conn_err = await ensure_connection_pool_and_langchain_db(
            connection_obj, db=db, user=current_user
        )
        if langchain_db:
            register_langchain_db(conn_id_int, langchain_db)
        elif conn_err:
            _log.warning("[debug/pipeline] connection pool setup failed: %s", conn_err)
    except HTTPException:
        raise
    except Exception as e:
        _log.warning("[debug/pipeline] connection setup error: %s", e)

    state: dict[str, Any] = {
        "query":                        query,
        "connection_id":                body.connection_id,
        "company_code":                 company_code,
        "user_id":                      str(getattr(current_user, "id", "") or ""),
        "chat_history":                 [],
        "gap_fill_instructions":        "",
        "replan_count":                 0,
        "sql_retry_count":              0,
        "reflection_count":             0,
        "structured_intent":            {},
        "grounded_tables":              [],
        "available_tables":             [],
        "hints":                        {},
        "early_sql":                    "",
        "feedback_decision":            "",
        "feedback_examples":            [],
        "feedback_rules":               [],
        "join_conditions":              [],
        "column_context":               {},
        "grounding_conflict":           None,
        "stale_hint":                   None,
        "transformed_queries":          {},
        "investigation_plan":           {},
        "execution_checklist":          [],
        "planner_context":              {},
        "plan_approved":                False,
        "planner_clarification_count":  0,
        "planner_clarification_notes":  [],
        "planner_pending_clarification":     None,
        "planner_pending_preview":           None,
        "planner_asked_questions":           [],
        "planner_reviewed_plan_fingerprint": "",
        "join_planning_failed":              False,
        "join_guardrail_blocked":            False,
        "validation_passed":                 False,
        "validation_errors":                 [],
    }

    steps: list[_StepResult] = []

    import nlsql.supervisor.phase1_breakdown as _p1_mod
    import nlsql.supervisor.feedback_node as _fb_mod
    import nlsql.supervisor.grounding_node as _gr_mod
    import nlsql.supervisor.clarification as _clar_mod
    import nlsql.supervisor.planner as _pl_mod
    import nlsql.supervisor.phase3_assembler as _p3_mod
    import nlsql.supervisor.phase4_context_validator as _p4_mod
    import nlsql.supervisor.phase5_sql_gen as _p5_mod
    import nlsql.post_graph.validator as _val_mod
    import nlsql.post_graph.executer as _exec_mod
    import nlsql.post_graph.reflector as _ref_mod
    import nlsql.post_graph.synthesiser as _syn_mod
    import nlsql.post_graph.explainer as _exp_mod

    def _noop_interrupt(payload=None):
        return {"approved": True}

    async def _async_noop_clarification(**kwargs):
        return "proceed"

    with (
        _patch.object(_p1_mod,  "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_fb_mod,  "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_gr_mod,  "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_clar_mod,"adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_clar_mod,"interrupt",              side_effect=_noop_interrupt),
        _patch.object(_pl_mod,  "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_pl_mod,  "interrupt",              side_effect=_noop_interrupt),
        _patch.object(_p3_mod,  "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_p4_mod,  "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_p4_mod,  "request_clarification",  new=_async_noop_clarification),
        _patch.object(_p5_mod,  "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_val_mod, "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_exec_mod,"adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_ref_mod, "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_syn_mod, "adispatch_custom_event", side_effect=_noop_event),
        _patch.object(_exp_mod, "adispatch_custom_event", side_effect=_noop_event),
    ):
        from nlsql.supervisor.phase1_breakdown import phase1_breakdown_node
        from nlsql.supervisor.feedback_node import feedback_node
        from nlsql.supervisor.grounding_node import grounding_node
        from nlsql.supervisor.planner import planner_node
        from nlsql.supervisor.phase3_assembler import phase3_assembler_node
        from nlsql.supervisor.phase4_context_validator import phase4_context_validator_node
        from nlsql.supervisor.phase5_sql_gen import phase5_sql_gen_node
        from nlsql.post_graph.validator import validator_node
        from nlsql.post_graph.executer import executer_node
        from nlsql.post_graph.reflector import reflector_node
        from nlsql.post_graph.synthesiser import synthesiser_node
        from nlsql.post_graph.explainer import explainer_node

        async def _step(node_fn, node_name: str, skip_reason: str | None = None) -> None:
            snap = dict(state)
            out: dict[str, Any] = {}
            err: Optional[str] = None
            t0 = time.perf_counter()
            if skip_reason:
                out = {"skipped": skip_reason}
            else:
                try:
                    out = await node_fn(state)
                    state.update(out)
                except Exception as e:
                    err = str(e)
                    _log.error("[debug/pipeline] %s failed: %s", node_name, e, exc_info=True)
            steps.append(_StepResult(
                node=node_name,
                input=snap,
                output=out,
                elapsed_s=round(time.perf_counter() - t0, 3),
                error=err,
            ))

        # Steps 1-4: supervisor pre-KB
        await _step(phase1_breakdown_node, "phase1_breakdown_node")
        await _step(feedback_node, "feedback_node")
        await _step(
            grounding_node, "grounding_node",
            skip_reason="early_sql set — grounding skipped" if state.get("early_sql") else None,
        )
        await _step(
            planner_node, "planner_node",
            skip_reason=(
                "early_sql set — planner skipped" if state.get("early_sql")
                else "grounding_conflict — planner skipped" if state.get("grounding_conflict") or state.get("stale_hint")
                else None
            ),
        )

        # Steps 5-7 shown steps
        await _step(phase3_assembler_node, "phase3_assembler_node")
        await _step(phase4_context_validator_node, "phase4_context_validator_node")
        await _step(phase5_sql_gen_node, "phase5_sql_gen_node")

        # Post-graph chain
        await _step(validator_node, "validator_node")
        await _step(
            executer_node, "executer_node",
            skip_reason=(
                "validation_passed=False — execution skipped"
                if not state.get("validation_passed", False)
                else "no generated_sql" if not state.get("generated_sql") else None
            ),
        )
        await _step(reflector_node, "reflector_node")
        await _step(synthesiser_node, "synthesiser_node")
        await _step(explainer_node, "explainer_node")

    return {
        "query": query,
        "connection_id": body.connection_id,
        "company_code": company_code,
        "total_steps": len(steps),
        "steps": [s.model_dump() for s in steps],
    }


# ---------------------------------------------------------------------------
# Debug sidepanel — LangSmith trace visibility (on-demand, not on stream path)
# ---------------------------------------------------------------------------

@router.get("/debug-trace/by-message/{message_id}")
async def debug_trace_by_message(
    message_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Resolve langsmith_run_id from a persisted assistant message, then fetch trace."""
    from nlsql.debug_trace import build_debug_trace, resolve_run_id_from_message

    try:
        run_id, session_id, company_code, connection_id = await resolve_run_id_from_message(
            db, message_id, current_user
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    try:
        payload = await build_debug_trace(
            run_id,
            db,
            company_code=company_code,
            connection_id=connection_id,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        _log.error(
            "[debug-trace] fetch failed message_id=%s run_id=%s: %s",
            message_id, run_id, exc, exc_info=True,
        )
        raise HTTPException(
            status_code=502,
            detail=f"Failed to fetch LangSmith trace: {exc}",
        ) from exc

    payload["message_id"] = message_id
    payload["session_id"] = session_id
    payload["connection_id"] = connection_id or None
    return payload


@router.get("/debug-trace/{run_id}")
async def debug_trace_by_run_id(
    run_id: str,
    connection_id: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Fetch LangSmith run tree for a stamped run_id and return accordion steps.

    Heavy work (LS HTTP + DB enrichment) runs only here — never on /stream.
    Frontend should gate the Debug button with its own NLSQL_DEBUG_MODE flag.
    """
    from nlsql.debug_trace import build_debug_trace

    run_id = (run_id or "").strip()
    if not run_id:
        raise HTTPException(status_code=400, detail="run_id required")

    company_code = str(getattr(current_user, "company_id", "") or "")
    conn_id_int = 0
    if connection_id and str(connection_id).isdigit():
        try:
            connection_obj = await get_accessible_connection_or_raise(
                db,
                connection_id=int(connection_id),
                current_user=current_user,
            )
            conn_id_int = int(connection_obj.id)
        except HTTPException:
            raise
        except Exception as exc:
            _log.warning("[debug-trace] connection resolve failed: %s", exc)

    try:
        return await build_debug_trace(
            run_id,
            db,
            company_code=company_code,
            connection_id=conn_id_int,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        _log.error("[debug-trace] fetch failed run_id=%s: %s", run_id, exc, exc_info=True)
        raise HTTPException(
            status_code=502,
            detail=f"Failed to fetch LangSmith trace: {exc}",
        ) from exc
