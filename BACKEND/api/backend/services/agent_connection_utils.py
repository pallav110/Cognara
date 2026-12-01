"""
agent_connection_utils.py
Shared connection pool helper for AI agent event generators.

Provides:
  - ensure_connection_pool_and_langchain_db — DUP-2: validate pool, build SQLDatabase
"""

import asyncio
import json
import logging
import os
import threading
from typing import Any, Optional, Tuple

from langchain_community.utilities import SQLDatabase
from sqlalchemy.exc import MissingGreenlet, OperationalError, TimeoutError as SQLAlchemyTimeoutError

from core.connection_pool import EXT_DB_POOL_TIMEOUT_SECONDS, connection_pool
from core.maven_db_guard import (
    MavenDBAccessRestrictedError,
    is_maven_db_access_allowed,
    is_maven_db_connection,
    unwrap_maven_db_restriction,
)
from nlsql.agent_core.tools import (
    cache_sql_database,
    get_cached_sql_database,
    register_langchain_db,
    sql_database_cache_key,
)


_LIVENESS_TIMEOUT = 5
_LIVENESS_SEMAPHORE = asyncio.Semaphore(5)
_BUILD_SQL_DATABASE_TIMEOUT = max(
    30,
    int(os.getenv("EXT_DB_BUILD_TIMEOUT_SECONDS", str(EXT_DB_POOL_TIMEOUT_SECONDS + 20))),
)
_BUILD_LOCKS: dict[str, threading.Lock] = {}
_BUILD_LOCKS_GUARD = threading.Lock()

logger = logging.getLogger(__name__)


def _get_datasource_build_lock(datasource_key: str) -> threading.Lock:
    with _BUILD_LOCKS_GUARD:
        lock = _BUILD_LOCKS.get(datasource_key)
        if lock is None:
            lock = threading.Lock()
            _BUILD_LOCKS[datasource_key] = lock
        return lock


def _connection_target_summary(
    *,
    connection_type: Any,
    connection_host: Any,
    connection_port: Any,
    connection_database: Any,
    connection_username: Any,
) -> str:
    return (
        f"type={connection_type} host={connection_host} port={connection_port} "
        f"database={connection_database} username={connection_username}"
    )


def _format_pool_diagnostics(engine: Any) -> str:
    try:
        pool = engine.pool
        parts = [f"pool_class={type(pool).__name__}"]
        for attr in ("size", "checkedin", "checkedout", "overflow"):
            fn = getattr(pool, attr, None)
            if callable(fn):
                try:
                    parts.append(f"{attr}={fn()}")
                except Exception:
                    pass
        status_fn = getattr(pool, "status", None)
        if callable(status_fn):
            try:
                parts.append(f"status={status_fn()}")
            except Exception:
                pass
        return " ".join(parts)
    except Exception as exc:
        return f"unavailable ({exc})"


def _log_sql_database_build_context(
    connection_id: Any,
    *,
    connection_type: Any,
    connection_host: Any,
    connection_port: Any,
    connection_database: Any,
    connection_username: Any,
    engine: Any,
    lazy_table_reflection: bool,
    include_tables: Optional[list],
    schema: Optional[str],
    event: str,
    detail: Optional[str] = None,
) -> None:
    target = _connection_target_summary(
        connection_type=connection_type,
        connection_host=connection_host,
        connection_port=connection_port,
        connection_database=connection_database,
        connection_username=connection_username,
    )
    pool_diag = _format_pool_diagnostics(engine)
    table_count = len(include_tables) if include_tables else 0
    msg = (
        f"SQLDatabase build {event} connection_id={connection_id} "
        f"lazy_table_reflection={lazy_table_reflection} include_tables={table_count} "
        f"schema={schema!r} target={target} pool={pool_diag}"
    )
    if detail:
        msg = f"{msg} detail={detail}"
    logger.warning(msg)


def _safe_attr(connection, name: str):
    # Prefer __dict__ to avoid triggering SQLAlchemy lazy-loads on expired ORM instances.
    conn_dict = getattr(connection, "__dict__", None)
    if isinstance(conn_dict, dict) and name in conn_dict:
        return conn_dict.get(name)
    try:
        return getattr(connection, name, None)
    except MissingGreenlet:
        return None
    except Exception:
        return None


def _connection_details_from_attrs(
    *,
    connection_type: Any,
    connection_host: Any,
    connection_port: Any,
    connection_database: Any,
    connection_username: Any,
    connection_encrypted_password: Any,
    connection,
) -> dict:
    return {
        "type": connection_type,
        "host": connection_host,
        "port": connection_port,
        "database": connection_database,
        "username": connection_username,
        "encrypted_password": connection_encrypted_password,
        "schema_name": _safe_attr(connection, "schema_name"),
        "ssl_mode": _safe_attr(connection, "ssl_mode") or "prefer",
        "is_read_only": _safe_attr(connection, "is_read_only"),
        "statement_timeout_ms": _safe_attr(connection, "statement_timeout_ms"),
    }


def _schema_adapter_tables(tables: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize persisted ``TableInfo`` rows for ``SchemaOnlyDatabaseAdapter``.

    File metadata is stored under ``schema_info`` while the adapter deliberately
    consumes catalog-shaped records with top-level columns.  Keep this
    translation at the source boundary so planner prompts see the parser's
    actual fields instead of an empty table definition.
    """
    normalized: list[dict[str, Any]] = []
    for table in tables:
        if not isinstance(table, dict):
            continue
        schema_info = table.get("schema_info")
        if not isinstance(schema_info, dict):
            normalized.append(table)
            continue
        normalized.append(
            {
                **table,
                "database_name": schema_info.get("database_name") or table.get("database_name"),
                "schema_name": schema_info.get("schema_name") or table.get("schema_name"),
                "table_name": schema_info.get("table_name") or table.get("table_name"),
                "table_comment": schema_info.get("table_comment") or table.get("table_comment"),
                "schema_info": {
                    **schema_info,
                    "columns": schema_info.get("columns") or table.get("columns") or [],
                    "foreign_keys": schema_info.get("foreign_keys") or table.get("foreign_keys") or [],
                },
            }
        )
    return normalized


async def _mongodb_schema_only_tables(
    connection,
    *,
    db: Optional[Any] = None,
) -> list[dict[str, Any]]:
    """Build SchemaOnly adapter tables from live / catalog Mongo fields."""
    fields: list[Any] = []
    if db is not None:
        try:
            from services.connection_groups.relatedness import load_schema_fields

            fields = await load_schema_fields(db, connection)
        except Exception as exc:
            logger.debug(
                "Mongo load_schema_fields failed connection_id=%s: %s",
                _safe_attr(connection, "id"),
                exc,
            )
    if not fields:
        from services.connection_groups.relatedness import _load_live_mongodb_fields_sync

        fields = await asyncio.to_thread(_load_live_mongodb_fields_sync, connection)

    by_table: dict[str, list[dict[str, Any]]] = {}
    for field in fields or []:
        table = str(getattr(field, "table", "") or "").strip()
        col = str(getattr(field, "field", "") or "").strip()
        if not table or not col:
            continue
        by_table.setdefault(table, []).append(
            {
                "name": col,
                "type": str(getattr(field, "base_type", "") or "unknown"),
                "nullable": True,
                "default": None,
                "comment": "",
            }
        )

    database_name = str(_safe_attr(connection, "database") or "")
    out: list[dict[str, Any]] = []
    for table_name, columns in sorted(by_table.items()):
        out.append(
            {
                "database_name": database_name,
                "schema_name": database_name,
                "table_name": table_name,
                "table_comment": None,
                "schema_info": {
                    "database_name": database_name,
                    "schema_name": database_name,
                    "table_name": table_name,
                    "table_comment": None,
                    "columns": columns,
                    "foreign_keys": [],
                    "source_type": "mongodb_live",
                },
            }
        )
    return out


async def ensure_connection_pool_and_langchain_db(
    connection,
    *,
    db: Optional[Any] = None,
    user: Optional[Any] = None,
    schema_to_use: Optional[str] = None,
    include_tables: Optional[list] = None,
    lazy_table_reflection: bool = True,
) -> Tuple[Optional[object], Optional[str]]:
    """
    Ensure the connection pool is established for ``connection`` and return a
    ``(langchain_db, error_message)`` tuple.

    - On success: ``(SQLDatabase instance, None)``
    - On failure: ``(None, user-friendly error message)``

    Args:
        connection: ORM Connection object with .id, .type, .host, .port,
                    .database, .username, .encrypted_password.
        db: Async DB session, required for source types whose schema is stored
            by ProactiveAI rather than reflected through SQLAlchemy (Tres proxy,
            Excel, CSV, and Google Sheets).
        user: Current User, required for those same source types.
        schema_to_use: Optional PostgreSQL schema name.
        include_tables: Optional list of table names to restrict the SQLDatabase.
        lazy_table_reflection: Passed through to SQLDatabase constructor.
    """
    connection_id = _safe_attr(connection, "id")
    connection_type = _safe_attr(connection, "type")
    connection_host = _safe_attr(connection, "host")
    connection_port = _safe_attr(connection, "port")
    connection_database = _safe_attr(connection, "database")
    connection_username = _safe_attr(connection, "username")
    connection_encrypted_password = _safe_attr(connection, "encrypted_password")

    if connection_id is None or not connection_type:
        return (None, "Connection details are unavailable. Please retry this request.")

    from services.tres_proxy import is_remote_query_proxy_connection

    # File-backed sources are queried through the bounded DuckDB file executor,
    # not a SQLAlchemy connection pool.  They still need to expose the exact
    # persisted parser schema to the governed planner so it can generate DuckDB
    # SQL and validate table/column references before execution.
    if str(connection_type).lower() in {"excel", "gsheet"}:
        if db is None or user is None:
            return (None, "File connection requires an authenticated user context.")

        from services.connection_metadata_service import ensure_connection_table_metadata
        from services.tres_proxy import SchemaOnlyDatabaseAdapter

        metadata_bundle = await ensure_connection_table_metadata(
            db, user=user, connection=connection
        )
        file_tables = metadata_bundle.get("tables", [])
        if not file_tables:
            return (
                None,
                "I couldn't find a usable table in this file yet. Refresh or re-upload the file, then try again.",
            )

        return (
            SchemaOnlyDatabaseAdapter(
                dialect="duckdb",
                tables=_schema_adapter_tables(file_tables),
            ),
            None,
        )

    # Mongo has no SQLAlchemy inspector — never build SQLDatabase on MongoClient.
    # Establish the mongo pool for later query execution, then expose collections
    # as schema-only so group/Spice chats don't trip connection_error.
    if str(connection_type).lower() in {"mongodb", "mongo"}:
        connection_details = _connection_details_from_attrs(
            connection_type=connection_type,
            connection_host=connection_host,
            connection_port=connection_port,
            connection_database=connection_database,
            connection_username=connection_username,
            connection_encrypted_password=connection_encrypted_password,
            connection=connection,
        )
        needs_pool_establish = connection_id not in connection_pool.pools
        if needs_pool_establish:
            established = await connection_pool.establish_connection(
                connection_id,
                connection_details,
            )
            if not established:
                return (
                    None,
                    "I couldn't connect to this MongoDB source. Check host, credentials, and network access.",
                )
        pool_info = connection_pool.pools.get(connection_id)
        if pool_info is None:
            return (None, "MongoDB connection pool is unavailable.")

        from services.tres_proxy import SchemaOnlyDatabaseAdapter

        try:
            adapter_tables = await _mongodb_schema_only_tables(connection, db=db)
        except Exception as exc:
            logger.warning(
                "Mongo schema-only adapter failed connection_id=%s: %s",
                connection_id,
                exc,
            )
            adapter_tables = []

        if not adapter_tables:
            from metakb.drivers.mongo.sampling import (
                is_system_collection,
                list_authorized_collection_names,
            )

            try:
                client = pool_info["pool"]
                db_instance = client[str(connection_database or "")]
                collection_names = [
                    name
                    for name in list_authorized_collection_names(db_instance)
                    if not is_system_collection(name)
                ]
                adapter_tables = [
                    {"table_name": name, "columns": []} for name in collection_names
                ]
            except Exception as exc:
                logger.warning(
                    "Mongo collection list failed connection_id=%s: %s",
                    connection_id,
                    exc,
                )
                return (
                    None,
                    (
                        "I'm having trouble reading MongoDB collections right now. "
                        "Please retry in a moment."
                    ),
                )

        if not adapter_tables:
            return (
                None,
                "I couldn't find any readable collections on this MongoDB connection.",
            )
        return (
            SchemaOnlyDatabaseAdapter(dialect="mongodb", tables=adapter_tables),
            None,
        )

    if is_remote_query_proxy_connection(connection):
        if db is None or user is None:
            return (None, "Proxy connection requires an authenticated user context.")

        from services.connection_metadata_service import ensure_connection_table_metadata
        from services.tres_proxy import SchemaOnlyDatabaseAdapter, TRES_PROXY_RETRY_MESSAGE

        metadata_bundle = await ensure_connection_table_metadata(
            db, user=user, connection=connection
        )
        proxy_tables = metadata_bundle.get("tables", [])
        if not proxy_tables:
            return (None, TRES_PROXY_RETRY_MESSAGE)

        return (SchemaOnlyDatabaseAdapter(dialect="mysql", tables=proxy_tables), None)

    connection_details = _connection_details_from_attrs(
        connection_type=connection_type,
        connection_host=connection_host,
        connection_port=connection_port,
        connection_database=connection_database,
        connection_username=connection_username,
        connection_encrypted_password=connection_encrypted_password,
        connection=connection,
    )

    needs_pool_establish = (
        connection_id not in connection_pool.pools
        or is_maven_db_connection(connection_details)
    )
    if needs_pool_establish:
        try:
            established = await connection_pool.establish_connection(
                connection_id,
                connection_details,
            )
        except MavenDBAccessRestrictedError:
            raise
        if not established:
            return (
                None,
                (
                    "I'm having trouble reaching the connected data source right now. "
                    "Please retry in a moment, or ask me to narrow the request and I will keep helping."
                ),
            )

    pool_info = connection_pool.pools.get(connection_id)
    if not pool_info:
        return (None, "Connection pool not available.")

    db_engine = pool_info["pool"]

    sql_db_kwargs = {"view_support": True, "sample_rows_in_table_info": 0}
    if lazy_table_reflection:
        sql_db_kwargs["lazy_table_reflection"] = True
    if include_tables:
        sql_db_kwargs["include_tables"] = include_tables

    if schema_to_use is None:
        schema_to_use = _safe_attr(connection, "schema_name")

    is_pg = str(connection_type).lower() == "postgresql"
    is_mysql = str(connection_type).lower() == "mysql"
    schema = schema_to_use if (is_pg or is_mysql) and schema_to_use else ("public" if is_pg else None)

    datasource_key = connection_pool.connection_keys.get(connection_id) or f"connection:{connection_id}"
    cache_key = sql_database_cache_key(
        datasource_key,
        schema=schema,
        include_tables=include_tables,
        lazy_table_reflection=lazy_table_reflection,
    )
    cached_langchain_db = get_cached_sql_database(cache_key)
    if cached_langchain_db is not None:
        register_langchain_db(connection_id, cached_langchain_db)
        logger.debug(
            "Reused cached SQLDatabase for connection_id=%s datasource_key=%s",
            connection_id,
            datasource_key[:12],
        )
        return (cached_langchain_db, None)

    build_lock = _get_datasource_build_lock(datasource_key)

    def _build_sql_database():
        with build_lock:
            cached = get_cached_sql_database(cache_key)
            if cached is not None:
                return cached

            _log_sql_database_build_context(
                connection_id,
                connection_type=connection_type,
                connection_host=connection_host,
                connection_port=connection_port,
                connection_database=connection_database,
                connection_username=connection_username,
                engine=db_engine,
                lazy_table_reflection=lazy_table_reflection,
                include_tables=include_tables,
                schema=schema,
                event="started",
            )
            try:
                langchain_db = SQLDatabase(
                    engine=db_engine,
                    schema=schema,
                    **sql_db_kwargs,
                )
            except ValueError as exc:
                # Handle stale include_tables gracefully (e.g., table dropped/renamed after cache write).
                include_list = sql_db_kwargs.get("include_tables")
                if not include_list or "include_tables" not in str(exc):
                    _log_sql_database_build_context(
                        connection_id,
                        connection_type=connection_type,
                        connection_host=connection_host,
                        connection_port=connection_port,
                        connection_database=connection_database,
                        connection_username=connection_username,
                        engine=db_engine,
                        lazy_table_reflection=lazy_table_reflection,
                        include_tables=include_tables,
                        schema=schema,
                        event="failed",
                        detail=str(exc),
                    )
                    raise

                base_kwargs = dict(sql_db_kwargs)
                base_kwargs.pop("include_tables", None)
                base_db = SQLDatabase(
                    engine=db_engine,
                    schema=schema,
                    **base_kwargs,
                )
                available = set(base_db.get_usable_table_names())
                filtered_include = [name for name in include_list if name in available]

                logger.warning(
                    "Sanitizing stale include_tables for connection_id=%s (requested=%s, kept=%s)",
                    connection_id,
                    len(include_list),
                    len(filtered_include),
                )

                if not filtered_include:
                    langchain_db = base_db
                else:
                    retry_kwargs = dict(base_kwargs)
                    retry_kwargs["include_tables"] = filtered_include
                    langchain_db = SQLDatabase(
                        engine=db_engine,
                        schema=schema,
                        **retry_kwargs,
                    )
            except Exception as exc:
                _log_sql_database_build_context(
                    connection_id,
                    connection_type=connection_type,
                    connection_host=connection_host,
                    connection_port=connection_port,
                    connection_database=connection_database,
                    connection_username=connection_username,
                    engine=db_engine,
                    lazy_table_reflection=lazy_table_reflection,
                    include_tables=include_tables,
                    schema=schema,
                    event="failed",
                    detail=f"{type(exc).__name__}: {exc}",
                )
                raise

            cache_sql_database(cache_key, langchain_db)
            return langchain_db

    _CONNECTION_FAILURE_MESSAGE = (
        "I'm having trouble reaching the connected data source right now. "
        "Please retry in a moment, or ask me to narrow the request and I will keep helping."
    )

    try:
        langchain_db = await asyncio.wait_for(
            asyncio.to_thread(_build_sql_database),
            timeout=_BUILD_SQL_DATABASE_TIMEOUT,
        )
    except asyncio.TimeoutError:
        _log_sql_database_build_context(
            connection_id,
            connection_type=connection_type,
            connection_host=connection_host,
            connection_port=connection_port,
            connection_database=connection_database,
            connection_username=connection_username,
            engine=db_engine,
            lazy_table_reflection=lazy_table_reflection,
            include_tables=include_tables,
            schema=schema,
            event=f"timed_out_after_{_BUILD_SQL_DATABASE_TIMEOUT}s",
            detail=(
                "worker thread still blocked; common causes are pool checkout wait "
                "(checkedout equals pool capacity), slow/unreachable host, or DB auth/connect hang"
            ),
        )
        return (None, _CONNECTION_FAILURE_MESSAGE)
    except (OperationalError, SQLAlchemyTimeoutError) as exc:
        logger.warning(
            "Database error building SQLDatabase for connection_id=%s: %s",
            connection_id,
            exc,
            exc_info=True,
        )
        return (None, _CONNECTION_FAILURE_MESSAGE)
    except Exception as exc:
        logger.warning(
            "Unexpected error building SQLDatabase for connection_id=%s: %s",
            connection_id,
            exc,
            exc_info=True,
        )
        return (None, _CONNECTION_FAILURE_MESSAGE)
    register_langchain_db(connection_id, langchain_db)
    return (langchain_db, None)


async def check_connection_liveness(connection) -> bool:
    """Attempt a real connection pool establish. Returns True if reachable, False otherwise.

    Acquires a semaphore (max 5 concurrent) and applies a 5s timeout so the
    health endpoint never stalls on a hanging backend.
    """
    connection_id = _safe_attr(connection, "id")
    connection_type = _safe_attr(connection, "type")
    if connection_id is None or not connection_type:
        return False

    async with _LIVENESS_SEMAPHORE:
        try:
            details = _connection_details_from_attrs(
                connection_type=connection_type,
                connection_host=_safe_attr(connection, "host"),
                connection_port=_safe_attr(connection, "port"),
                connection_database=_safe_attr(connection, "database"),
                connection_username=_safe_attr(connection, "username"),
                connection_encrypted_password=_safe_attr(connection, "encrypted_password"),
                connection=connection,
            )

            if connection_id in connection_pool.pools:
                pool_info = connection_pool.pools[connection_id]
                if pool_info.get("is_maven_db") and not is_maven_db_access_allowed():
                    raise MavenDBAccessRestrictedError()
                return True

            if is_maven_db_connection(details) and not is_maven_db_access_allowed():
                raise MavenDBAccessRestrictedError()

            established = await asyncio.wait_for(
                connection_pool.establish_connection(connection_id, details),
                timeout=_LIVENESS_TIMEOUT,
            )
            if established:
                await connection_pool.close_connection(connection_id)
                return True
            return False
        except MavenDBAccessRestrictedError:
            raise
        except asyncio.TimeoutError:
            logger.warning("Connection liveness check timed out for ID %s", connection_id)
            return False
        except Exception as exc:
            restricted = unwrap_maven_db_restriction(exc)
            if restricted is not None:
                raise restricted
            return False


async def build_db_executor(
    db: Optional[Any] = None,
    connection_id: Optional[int] = None,
    db_executor_override: Optional[Any] = None,
) -> Optional[Any]:
    """
    Build a callable db_executor (sql: str -> List[dict]) or return provided override.
    Supports existing connection pools and DB connection resolution.
    Returns None if no live connection is available.
    """
    if db_executor_override:
        return db_executor_override
    if not connection_id:
        return None

    def _executor_concurrency(engine: Any, *, is_maven_db: bool, max_overflow: int) -> int:
        if is_maven_db:
            return 4
        try:
            return max(1, int(engine.pool.size()) + max_overflow)
        except (AttributeError, TypeError, ValueError):
            # Some SQLAlchemy pool implementations do not expose size().
            return 4

    try:
        from core.connection_pool import EXT_MAX_OVERFLOW, connection_pool
        pool_info = connection_pool.pools.get(connection_id)
        if pool_info and pool_info.get("pool"):
            if pool_info.get("is_maven_db") and not is_maven_db_access_allowed():
                raise MavenDBAccessRestrictedError()
            engine = pool_info["pool"]
            def _exec(sql: str):
                from sqlalchemy import text
                from utils.query_timeout import apply_statement_timeout, estimate_query_timeout_seconds
                timeout_s = estimate_query_timeout_seconds(sql)
                with engine.connect() as conn:
                    apply_statement_timeout(conn, timeout_s)
                    res = conn.execute(text(sql))
                    return [dict(r._mapping) for r in res]
            _exec._kb_max_concurrency = _executor_concurrency(
                engine,
                is_maven_db=bool(pool_info.get("is_maven_db")),
                max_overflow=EXT_MAX_OVERFLOW,
            )
            logger.info(
                "Built db_executor from cached pool connection_id=%s concurrency=%s",
                connection_id,
                _exec._kb_max_concurrency,
            )
            return _exec

        if db:
            from sqlalchemy import select
            from models import Connection
            stmt = select(Connection).where(Connection.id == connection_id)
            res = await db.execute(stmt)
            conn_obj = res.scalar_one_or_none()
            if conn_obj:
                if str(getattr(conn_obj, "type", "") or "").lower() in {"excel", "gsheet"}:
                    from services.duckdb_source_executor import execute_query, source_from_connection

                    source = source_from_connection(conn_obj)
                    timeout_seconds = max(
                        1,
                        int(getattr(conn_obj, "statement_timeout_ms", 30000) or 30000) // 1000,
                    )

                    def _file_exec(sql: str):
                        return execute_query(sql, source, timeout_seconds=timeout_seconds)

                    # Parsing plus in-memory DuckDB is deliberately serialized
                    # per worker to keep file-source memory and download use bounded.
                    _file_exec._kb_max_concurrency = 1
                    logger.info(
                        "Built bounded DuckDB KB executor for file connection_id=%s",
                        connection_id,
                    )
                    return _file_exec

                details = _connection_details_from_attrs(
                    connection_type=conn_obj.type,
                    connection_host=conn_obj.host,
                    connection_port=conn_obj.port,
                    connection_database=conn_obj.database,
                    connection_username=conn_obj.username,
                    connection_encrypted_password=conn_obj.encrypted_password,
                    connection=conn_obj,
                )
                if is_maven_db_connection(details) and not is_maven_db_access_allowed():
                    raise MavenDBAccessRestrictedError()
                established = await connection_pool.establish_connection(connection_id, details)
                if established:
                    pool_info = connection_pool.pools.get(connection_id)
                    if pool_info and pool_info.get("pool"):
                        engine = pool_info["pool"]
                        def _exec(sql: str):
                            from sqlalchemy import text
                            from utils.query_timeout import apply_statement_timeout, estimate_query_timeout_seconds
                            timeout_s = estimate_query_timeout_seconds(sql)
                            with engine.connect() as conn:
                                apply_statement_timeout(conn, timeout_s)
                                res = conn.execute(text(sql))
                                return [dict(r._mapping) for r in res]
                        _exec._kb_max_concurrency = _executor_concurrency(
                            engine,
                            is_maven_db=bool(pool_info.get("is_maven_db")),
                            max_overflow=EXT_MAX_OVERFLOW,
                        )
                        logger.info(
                            "Built db_executor from newly established pool connection_id=%s concurrency=%s",
                            connection_id,
                            _exec._kb_max_concurrency,
                        )
                        return _exec
    except MavenDBAccessRestrictedError:
        raise
    except Exception as exc:
        restricted = unwrap_maven_db_restriction(exc)
        if restricted is not None:
            raise restricted
        logger.warning("Failed to build db_executor for connection_id=%s: %s", connection_id, exc)

    return None
