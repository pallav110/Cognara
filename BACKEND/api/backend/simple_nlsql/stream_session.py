"""DB session for SSE catalog-direct streams (outlives request-scoped get_db)."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import db_manager
from models import Connection


@asynccontextmanager
async def catalog_direct_db_session(
    connection_id: int,
) -> AsyncIterator[tuple[AsyncSession, Connection]]:
    """
    Yield a session + Connection bound for the lifetime of an SSE body iterator.

    Request-scoped ``get_db`` is torn down when the route returns StreamingResponse;
    catalog-direct work must not use that session or ORM instances loaded on it.
    """
    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()

    async with db_manager.SessionLocal() as session:
        connection = await session.get(Connection, connection_id)
        if connection is None:
            raise LookupError(f"connection {connection_id} not found")
        yield session, connection


MONGO_ENGINES = frozenset({"mongodb", "mongo"})


async def iter_catalog_routing_sse_events(
    *,
    query: str,
    db_type: str,
    conn_id_int: int,
    catalog_snapshot: Any,
    catalog_pins: dict[str, Any],
    chat_history: list[dict[str, Any]] | None,
    db_session_id: int,
    user_name: str = "",
    user_tz: str | None = None,
    user_localtime: str | None = None,
    effective_tables: list[str] | None = None,
) -> AsyncGenerator[str, None]:
    """Yield raw catalog-direct SSE frames (Mongo or SQL) on a stream-lived session.

    Deliberately un-gated: callers apply their own eligibility rules so that
    main chat's primary Mongo route (no snapshot requirement) and the stricter
    readiness-bypass route can share one dispatch without drifting.
    """
    engine = str(db_type or "").strip().lower()
    async with catalog_direct_db_session(conn_id_int) as (stream_db, stream_conn):
        if engine in MONGO_ENGINES:
            from simple_nlsql.mongo import stream_mongo_chat_events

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
            return

        from simple_nlsql.sql import stream_sql_catalog_chat_events

        async for event in stream_sql_catalog_chat_events(
            query=query,
            connection=stream_conn,
            catalog_snapshot=catalog_snapshot,
            catalog_pins=catalog_pins,
            chat_history=chat_history or [],
            db_session_id=db_session_id,
            db=stream_db,
            effective_tables=list(effective_tables or []) or None,
            user_name=user_name,
            user_tz=user_tz,
            user_localtime=user_localtime,
        ):
            yield event


def catalog_direct_streaming_response(
    *,
    query: str,
    db_type: str,
    catalog_snapshot: Any,
    catalog_pins: dict[str, Any],
    connection_obj: Any,
    connection_error: str | None,
    conn_id_int: int,
    db_session_id: int,
    db: AsyncSession,
    chat_history: list[dict[str, Any]] | None,
    user_name: str,
    user_tz: str | None,
    user_localtime: str | None,
    effective_tables: list[str] | None,
    metakb_scope_tables: list[str],
    run_sql: str,
    is_resume: bool,
    is_skip: bool,
    use_full_nlsql_graph: bool,
    thread_id: str,
    stream_with_heartbeat: Callable[..., Any],
    heartbeat_seconds: float,
) -> StreamingResponse | None:
    from knowledge_base.governance.readiness_service import catalog_direct_can_run

    if not catalog_direct_can_run(
        db_type=db_type,
        catalog_snapshot=catalog_snapshot,
        catalog_pins=catalog_pins,
        connection_error=connection_error,
        connection_obj=connection_obj,
        run_sql=run_sql,
        is_resume=is_resume,
        is_skip=is_skip,
        use_full_nlsql_graph=use_full_nlsql_graph,
    ):
        return None

    scope_tables = metakb_scope_tables if metakb_scope_tables else (effective_tables or [])

    async def _catalog_stream() -> AsyncGenerator[str, None]:
        async for event in iter_catalog_routing_sse_events(
            query=query,
            db_type=db_type,
            conn_id_int=conn_id_int,
            catalog_snapshot=catalog_snapshot,
            catalog_pins=catalog_pins,
            chat_history=chat_history,
            db_session_id=db_session_id,
            user_name=user_name,
            user_tz=user_tz,
            user_localtime=user_localtime,
            effective_tables=scope_tables,
        ):
            yield event

    return StreamingResponse(
        stream_with_heartbeat(
            _catalog_stream(),
            heartbeat_seconds=heartbeat_seconds,
            stream_id=thread_id,
        ),
        media_type="text/event-stream",
        headers={
            "X-Accel-Buffering": "no",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )


_CATALOG_GRAPH_FAILURE_FRAGMENTS = (
    "i could not build",
    "could not connect",
    "catalog is not available",
    "schema catalog is not available",
    "collection catalog is not available",
)


def _catalog_graph_turn_usable(turn: Any) -> bool:
    sql = str(getattr(turn, "sql_query", None) or "").strip()
    if sql:
        return True
    text = str(getattr(turn, "text", None) or "").strip()
    if not text:
        return False
    lowered = text.lower()
    return not any(fragment in lowered for fragment in _CATALOG_GRAPH_FAILURE_FRAGMENTS)


def _assist_payload_from_turn(
    turn: Any,
    *,
    sql_source: str,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if not _catalog_graph_turn_usable(turn):
        return None
    sql = str(getattr(turn, "sql_query", None) or "").strip()
    if not sql:
        return None
    payload: dict[str, Any] = {
        "final_response": str(getattr(turn, "text", None) or "").strip(),
        "generated_sql": sql,
        "query_result": list(getattr(turn, "query_result", None) or []),
        "validation_passed": True,
        "validation_errors": [],
        "sql_source": sql_source,
    }
    mongo_collection = getattr(turn, "mongo_collection", None)
    if mongo_collection:
        payload["mongo_collection"] = mongo_collection
    if extra:
        payload.update(extra)
    return payload


async def run_assist_mongo_turn(
    *,
    surface: str,
    db: AsyncSession,
    connection: Any,
    company_code: str,
    query: str,
    prior_sql: str = "",
    effective_tables: list[str] | None,
    chat_history: list[dict[str, Any]] | None,
    user_name: str = "",
    user_tz: str | None = None,
    user_localtime: str | None = None,
) -> dict[str, Any] | None:
    """
    Dashboard/report Mongo assist — same routing as main chat (mongo_kb / mongo_jev).
    Never uses the SQL LangGraph. Returns None only when assist is disabled.
    """
    import logging

    from simple_nlsql.chat_routing import is_mongo_db_type, resolve_mongo_turn_route
    from simple_nlsql.settings import (
        DASHBOARD_CATALOG_DIRECT_ENABLED,
        REPORT_CATALOG_DIRECT_ENABLED,
    )

    _log = logging.getLogger(__name__)
    conn_id = int(getattr(connection, "id", 0) or 0)
    db_type = str(getattr(connection, "type", "") or "").strip().lower()
    if not is_mongo_db_type(db_type) or conn_id <= 0 or not (query or "").strip():
        return None

    enabled = (
        DASHBOARD_CATALOG_DIRECT_ENABLED
        if surface == "dashboard"
        else REPORT_CATALOG_DIRECT_ENABLED
    )
    if not enabled:
        return None

    if not company_code:
        company_code = str(getattr(connection, "company_code", "") or "")

    mongo_turn_route, _meta = await resolve_mongo_turn_route(
        db,
        company_code=company_code,
        connection_id=conn_id,
        query=query.strip(),
        db_type=db_type,
    )
    if mongo_turn_route not in {"mongo_kb", "mongo_jev"}:
        _log.warning(
            "[assist_mongo] could not resolve route connection=%s route=%s",
            conn_id,
            mongo_turn_route,
        )
        return {
            "final_response": "Mongo assist could not resolve mongo_kb or mongo_jev routing.",
            "generated_sql": "",
            "query_result": [],
            "validation_passed": False,
            "validation_errors": ["mongo_route_unresolved"],
            "sql_source": "mongo_assist_error",
        }

    from services.agent_connection_utils import ensure_connection_pool_and_langchain_db

    _langchain_db, pool_err = await ensure_connection_pool_and_langchain_db(
        connection,
        db=db,
    )
    if pool_err:
        _log.warning("[assist_mongo] pool failed connection=%s: %s", conn_id, pool_err)
        return {
            "final_response": pool_err,
            "generated_sql": "",
            "query_result": [],
            "validation_passed": False,
            "validation_errors": ["connection_pool"],
            "sql_source": "mongo_assist_error",
        }

    scope = list(effective_tables or [])
    try:
        if mongo_turn_route == "mongo_jev":
            from jev_nlsql.store import load_ready_snapshot
            from simple_nlsql.mongo.stream import execute_mongo_jev_turn

            loaded = await load_ready_snapshot(
                db,
                company_code=str(company_code),
                connection_id=conn_id,
            )
            if loaded is None or loaded.catalog is None:
                return {
                    "final_response": (
                        "Jev-Luna schema is not ready for this connection yet. "
                        "Complete connection metadata refresh, then try again."
                    ),
                    "generated_sql": "",
                    "query_result": [],
                    "validation_passed": False,
                    "validation_errors": ["jev_snapshot_not_ready"],
                    "sql_source": "mongo_assist_error",
                }
            turn = await execute_mongo_jev_turn(
                query=query.strip(),
                connection=connection,
                jev_catalog=loaded.catalog,
                chat_history=chat_history,
                user_tz=user_tz,
                user_localtime=user_localtime,
                user_name=user_name,
                prior_sql=prior_sql,
                db=db,
                company_code=company_code,
            )
            sql_source = "mongo_jev"
        else:
            from simple_nlsql.catalog_resolve import (
                catalog_unavailable_message,
                resolve_catalog_context,
            )
            from simple_nlsql.mongo.stream import (
                execute_mongo_catalog_turn,
                execute_mongo_jev_turn,
            )

            _readiness, catalog_snapshot, catalog_pins = await resolve_catalog_context(
                db,
                company_code=str(company_code),
                connection_id=conn_id,
                effective_tables=scope,
                blocked_message=catalog_unavailable_message(getattr(connection, "type", None)),
            )
            if catalog_snapshot is None or str(
                (catalog_pins or {}).get("catalog_source") or ""
            ) == "unavailable":
                _log.info(
                    "[assist_mongo] mongo_kb MetaKB unavailable — downgrade to mongo_jev connection=%s",
                    conn_id,
                )
                from jev_nlsql.store import load_ready_snapshot

                loaded = await load_ready_snapshot(
                    db,
                    company_code=str(company_code),
                    connection_id=conn_id,
                )
                if loaded is None or loaded.catalog is None:
                    blocked = str(
                        (catalog_pins or {}).get("schema_explorer_blocked_message")
                        or "Collection catalog is not available for this MongoDB connection yet."
                    )
                    return {
                        "final_response": blocked,
                        "generated_sql": "",
                        "query_result": [],
                        "validation_passed": False,
                        "validation_errors": ["metakb_and_jev_unavailable"],
                        "sql_source": "mongo_assist_error",
                    }
                turn = await execute_mongo_jev_turn(
                    query=query.strip(),
                    connection=connection,
                    jev_catalog=loaded.catalog,
                    chat_history=chat_history,
                    user_tz=user_tz,
                    user_localtime=user_localtime,
                    user_name=user_name,
                    prior_sql=prior_sql,
                    db=db,
                    company_code=company_code,
                )
                sql_source = "mongo_jev"
            else:
                turn = await execute_mongo_catalog_turn(
                    query=query.strip(),
                    connection=connection,
                    catalog_snapshot=catalog_snapshot,
                    catalog_pins=catalog_pins,
                    chat_history=chat_history,
                    user_tz=user_tz,
                    user_localtime=user_localtime,
                    user_name=user_name,
                    prior_sql=prior_sql,
                    db=db,
                    company_code_for_jev=company_code,
                )
                sql_source = "mongo_kb"
    except Exception as exc:
        _log.warning("[assist_mongo] turn failed connection=%s: %s", conn_id, exc, exc_info=True)
        return {
            "final_response": "Mongo analytics failed unexpectedly. Please try again.",
            "generated_sql": "",
            "query_result": [],
            "validation_passed": False,
            "validation_errors": ["mongo_assist_exception"],
            "sql_source": "mongo_assist_error",
        }

    payload = _assist_payload_from_turn(turn, sql_source=sql_source)
    if payload is None:
        _log.warning(
            "[assist_mongo] turn not usable connection=%s text=%r",
            conn_id,
            str(getattr(turn, "text", None) or "")[:160],
        )
        return None
    _log.info(
        "[assist_mongo] ok connection=%s route=%s sql_len=%d rows=%d",
        conn_id,
        sql_source,
        len(payload.get("generated_sql") or ""),
        len(payload.get("query_result") or []),
    )
    return payload


async def run_assist_catalog_turn(
    *,
    db: AsyncSession,
    connection: Any,
    company_code: str,
    query: str,
    prior_sql: str = "",
    effective_tables: list[str] | None,
    chat_history: list[dict[str, Any]] | None,
    user_name: str = "",
    user_tz: str | None = None,
    user_localtime: str | None = None,
) -> dict[str, Any] | None:
    """
    One catalog-direct turn for dashboard/report assist surfaces.
    Returns graph-like state fields or None to fall back to nlsql graph.
    """
    import logging

    from knowledge_base.governance.readiness_service import catalog_direct_can_run
    from simple_nlsql.catalog_resolve import (
        catalog_unavailable_message,
        resolve_catalog_context,
    )

    _log = logging.getLogger(__name__)
    conn_id = int(getattr(connection, "id", 0) or 0)
    if conn_id <= 0 or not (query or "").strip():
        return None

    db_type = str(getattr(connection, "type", "") or "mysql").strip().lower()
    scope = list(effective_tables or [])
    catalog_readiness, catalog_snapshot, catalog_pins = await resolve_catalog_context(
        db,
        company_code=str(company_code or ""),
        connection_id=conn_id,
        effective_tables=scope,
        blocked_message=catalog_unavailable_message(getattr(connection, "type", None)),
    )
    if not catalog_direct_can_run(
        db_type=db_type,
        catalog_snapshot=catalog_snapshot,
        catalog_pins=catalog_pins,
        connection_error=None,
        connection_obj=connection,
        run_sql="",
        is_resume=False,
        is_skip=False,
        use_full_nlsql_graph=False,
    ):
        return None

    try:
        if db_type in {"mongodb", "mongo"}:
            _log.warning(
                "[assist_catalog] mongo engine reached SQL catalog-direct gate connection=%s "
                "(should use run_assist_mongo_turn)",
                conn_id,
            )
            return None
        else:
            from simple_nlsql.sql.stream import execute_sql_catalog_turn

            turn = await execute_sql_catalog_turn(
                query=query.strip(),
                connection=connection,
                catalog_snapshot=catalog_snapshot,
                catalog_pins=catalog_pins,
                chat_history=chat_history or [],
                effective_tables=scope or None,
                user_name=user_name,
                user_tz=user_tz,
                user_localtime=user_localtime,
                prior_sql=prior_sql,
            )
    except Exception as exc:
        _log.warning("[assist_catalog] turn failed connection=%s: %s", conn_id, exc, exc_info=True)
        return None

    payload = _assist_payload_from_turn(turn, sql_source="catalog_direct")
    if payload is None:
        _log.warning(
            "[assist_catalog] turn not usable connection=%s text=%r",
            conn_id,
            str(getattr(turn, "text", None) or "")[:160],
        )
        return None
    _log.info(
        "[assist_catalog] ok connection=%s sql_len=%d rows=%d prior_sql_len=%d",
        conn_id,
        len(payload.get("generated_sql") or ""),
        len(payload.get("query_result") or []),
        len(prior_sql or ""),
    )
    return payload


async def try_catalog_graph_fallback_turn(
    state: dict[str, Any],
    config: dict[str, Any],
) -> dict[str, Any] | None:
    """Run catalog-direct once for governed-graph failure; None → use schema explorer."""
    import logging

    from langchain_core.callbacks.manager import adispatch_custom_event

    from nlsql.fallback.trigger import _catalog_pins_from_state
    from simple_nlsql.catalog_pins import metakb_visible_catalog_tables

    _log = logging.getLogger(__name__)
    configurable = dict(config.get("configurable") or {})
    connection = configurable.get("connection")
    if connection is None:
        return None

    catalog_snapshot = configurable.get("catalog_snapshot")
    catalog_pins = _catalog_pins_from_state(state)
    if catalog_snapshot is None and (
        str(state.get("catalog_source") or "") == "metakb" or catalog_pins.get("metakb_catalog_id")
    ):
        try:
            from simple_nlsql.catalog_resolve import resolve_pinned_catalog_for_explorer
            from simple_nlsql.nodes.explorer import _build_explorer_request

            request = _build_explorer_request(state)
            catalog_snapshot = await resolve_pinned_catalog_for_explorer(request, config=config)
        except Exception as exc:
            _log.warning("[catalog_graph_fallback] snapshot resolve failed: %s", exc)
    if catalog_snapshot is None:
        return None

    query = str(state.get("query") or "").strip()
    if not query:
        return None

    chat_history = state.get("chat_history") or []
    scope_tables = metakb_visible_catalog_tables(state) or list(state.get("effective_tables") or [])
    user_name = str(state.get("user_name") or "")
    user_tz = state.get("user_tz")
    user_localtime = state.get("user_localtime")
    engine = str(state.get("db_type") or getattr(connection, "type", "") or "mysql").strip().lower()

    try:
        if engine in {"mongodb", "mongo"}:
            _log.info(
                "[catalog_graph_fallback] skip mongo catalog turn — use mongo_kb/mongo_jev assist routing",
            )
            return None
        else:
            from simple_nlsql.sql.stream import execute_sql_catalog_turn

            turn = await execute_sql_catalog_turn(
                query=query,
                connection=connection,
                catalog_snapshot=catalog_snapshot,
                catalog_pins=catalog_pins,
                chat_history=chat_history,
                effective_tables=scope_tables or None,
                user_name=user_name,
                user_tz=user_tz,
                user_localtime=user_localtime,
            )
    except Exception as exc:
        _log.warning("[catalog_graph_fallback] turn failed: %s", exc, exc_info=True)
        return None

    if not _catalog_graph_turn_usable(turn):
        _log.info("[catalog_graph_fallback] catalog turn not usable — schema explorer")
        return None

    await adispatch_custom_event(
        "fallback_started",
        {"trigger": "catalog_graph_fallback", "path": "catalog_direct"},
        config=config,
    )
    _log.info(
        "[catalog_graph_fallback] succeeded connection=%s rows=%d",
        getattr(connection, "id", "?"),
        len(getattr(turn, "query_result", None) or []),
    )
    path = "catalog_direct"
    pipeline_summary = getattr(turn, "pipeline_summary", None)
    if isinstance(pipeline_summary, dict) and pipeline_summary.get("path"):
        path = str(pipeline_summary["path"])

    return {
        "final_response": turn.text,
        "generated_sql": turn.sql_query or "",
        "query_result": turn.query_result or [],
        "validation_passed": bool((turn.sql_query or "").strip()),
        "fallback_attempted": True,
        "fallback_source": "catalog_direct",
        "answer_authority": "metakb_catalog",
        "fallback_trace": {"trigger": "catalog_graph_fallback", "path": path},
    }
