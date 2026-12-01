import asyncio
import logging
from langchain_core.callbacks.manager import adispatch_custom_event
from sqlalchemy import select, text
from nlsql.prompts_v2 import ERROR_FRIENDLY_MESSAGE_PROMPT
from nlsql.state import NLSQLState
from config.database import db_manager
from core.connection_pool import connection_pool
from models import Connection
from services.llm_provider import get_llm_lite
from services.duckdb_source_executor import execute_query as execute_file_query, source_from_connection
from services.spice_client import SpiceClientError, execute_spice_sql, spice_enabled
from services.sql_postprocess import postprocess_sql
from services.tres_proxy import TresProxyError, execute_remote_query, is_remote_query_proxy_connection
from utils.query_timeout import apply_statement_timeout, estimate_query_timeout_seconds
from utils.report_helpers import convert_decimals_for_json
from nlsql.step_narration import narrate_step

_log = logging.getLogger("nlsql.post_graph.executer")


async def _emit_executer_complete(row_count: int) -> None:
    message = f"Query returned {row_count} row(s)."
    await narrate_step("executer", message)
    await adispatch_custom_event("executer_complete", {"rows": row_count, "message": message})

# Small cushion so the DB cancels first; asyncio.wait_for is a backstop only.
_WAIT_FOR_BUFFER_SECONDS = 2.0


def _should_execute_via_spice(state: NLSQLState) -> bool:
    """Group federated SQL goes to Spice when the feature flag is on."""
    if not spice_enabled():
        return False
    if not state.get("group_id"):
        return False
    # Single-member group answers stay on the direct driver path.
    if state.get("group_execution_mode") == "single":
        return False
    return True


async def _format_error_for_user(technical_error: str) -> str:
    """Convert technical error to user-friendly message using lite LLM."""
    try:
        llm = get_llm_lite()
        prompt = ERROR_FRIENDLY_MESSAGE_PROMPT.format(technical_error=technical_error)

        response = await llm.ainvoke([
            {"role": "system", "content": "Convert technical errors to friendly, conversational messages."},
            {"role": "user", "content": prompt},
        ])

        friendly_msg = getattr(response, "content", "").strip()
        if friendly_msg:
            return friendly_msg
        return technical_error

    except Exception:
        # Fallback friendly messages
        err_lower = technical_error.lower()
        if "timeout" in err_lower:
            return "I wasn't able to run the query in time—it was taking too long. Try adding more specific filters or narrowing your date range."
        elif "connection" in err_lower:
            return "I ran into an issue connecting to the database. Please check your connection and try again."
        elif "syntax" in err_lower or "invalid" in err_lower:
            return "I couldn't understand the query structure. Could you try rephrasing your question?"
        elif "unknown" in err_lower and "column" in err_lower:
            return "I wasn't able to find that column in the database. Check the spelling or pick a different column."
        elif "unknown" in err_lower and "table" in err_lower:
            return "I wasn't able to find that table in the database. Check the spelling or try a different table."
        else:
            return "I ran into an issue running your query. Please try again or rephrase."


async def executer_node(state: NLSQLState) -> dict:
    sql = (state.get("generated_sql") or "").strip()
    connection_id = state.get("connection_id", "")

    await adispatch_custom_event("executer_start", {"message": "Executing query..."})

    if not sql:
        return {"query_result": [], "execution_error": "No SQL to execute", "rows_count": 0}

    # Connection-group federated SQL → Spice (Phase 1).
    if _should_execute_via_spice(state):
        from services.connection_groups.spicepod import (
            SpiceGroupIsolationError,
            assert_spice_sql_in_group,
            rewrite_sql_for_spice,
        )

        schema_card = state.get("group_schema_card")
        pref_cid = state.get("connection_id")
        try:
            pref_cid_int = int(pref_cid) if pref_cid is not None and str(pref_cid).isdigit() else None
        except (TypeError, ValueError):
            pref_cid_int = None
        spice_sql = rewrite_sql_for_spice(
            sql,
            schema_card,
            preferred_connection_id=pref_cid_int,
            table_bindings=state.get("grounded_table_bindings"),
        )
        try:
            # Same spicepod may hold every group's datasets — block cross-group SQL.
            assert_spice_sql_in_group(spice_sql, schema_card)
        except SpiceGroupIsolationError as e:
            tech_err = str(e)
            _log.warning(
                "[executer] SPICE_GROUP_ISOLATION group_id=%s err=%s sql=%s",
                state.get("group_id"),
                tech_err,
                spice_sql[:300],
            )
            return {
                "query_result": [],
                "execution_error": (
                    "That query reached outside this connection group. "
                    "Ask using only the databases in this group."
                ),
                "raw_execution_error": tech_err,
                "rows_count": 0,
            }

        timeout_s = estimate_query_timeout_seconds(spice_sql)
        try:
            _log.info(
                "[executer] START (spice) group_id=%s sql_len=%d timeout=%ds rewritten=%s",
                state.get("group_id"),
                len(spice_sql),
                timeout_s,
                spice_sql != sql,
            )
            if spice_sql != sql:
                _log.info("[executer] SPICE_SQL_REWRITE before=%s after=%s", sql[:300], spice_sql[:300])
            rows = await execute_spice_sql(spice_sql, timeout_seconds=float(timeout_s))
            rows = convert_decimals_for_json(rows) if rows else []
            await _emit_executer_complete(len(rows))
            _log.info("[executer] SUCCESS (spice) rows=%d", len(rows))
            return {
                "query_result": rows,
                "execution_error": None,
                "raw_execution_error": None,
                "rows_count": len(rows),
            }
        except SpiceClientError as e:
            tech_err = str(e)
            _log.error("[executer] SPICE_ERROR: %s", tech_err[:200])
            friendly_err = getattr(e, "user_message", None) or await _format_error_for_user(tech_err)
            return {
                "query_result": [],
                "execution_error": friendly_err,
                "raw_execution_error": tech_err,
                "rows_count": 0,
            }
        except Exception as e:
            tech_err = str(e)
            _log.error("[executer] SPICE_UNEXPECTED_ERROR: %s", tech_err[:200])
            friendly_err = await _format_error_for_user(tech_err)
            return {
                "query_result": [],
                "execution_error": friendly_err,
                "raw_execution_error": tech_err,
                "rows_count": 0,
            }

    # Resolve pool
    pool = None
    conn_id_int = None
    try:
        conn_id_int = int(connection_id) if str(connection_id).isdigit() else None
        if conn_id_int is not None:
            pool = connection_pool.pools.get(conn_id_int)
        if pool is None:
            pool = connection_pool.pools.get(connection_id)
    except Exception:
        pass

    if pool is None:
        # File-backed sources never create a SQLAlchemy pool.  Execute only via
        # the bounded DuckDB source executor, which reparses the current asset
        # and enforces its SELECT-only/table-allowlist/row-memory-time limits.
        file_connection = await _resolve_file_source_connection(
            conn_id_int if conn_id_int is not None else connection_id
        )
        if file_connection is not None:
            timeout_s = _file_query_timeout_seconds(file_connection)
            try:
                _log.info("[executer] START (file source) sql_len=%d timeout=%ds", len(sql), timeout_s)
                rows = await asyncio.wait_for(
                    asyncio.to_thread(
                        execute_file_query,
                        sql,
                        source_from_connection(file_connection),
                        timeout_s,
                    ),
                    timeout=timeout_s + _WAIT_FOR_BUFFER_SECONDS,
                )
                rows = convert_decimals_for_json(rows) if rows else []
                await _emit_executer_complete(len(rows))
                _log.info("[executer] SUCCESS (file source) rows=%d", len(rows))
                return {"query_result": rows, "execution_error": None, "raw_execution_error": None, "rows_count": len(rows)}
            except asyncio.TimeoutError:
                tech_err = f"Query timed out after {timeout_s} seconds"
                _log.warning("[executer] TIMEOUT (file source): %s", tech_err)
                friendly_err = await _format_error_for_user(tech_err)
                return {"query_result": [], "execution_error": friendly_err, "raw_execution_error": tech_err, "rows_count": 0}
            except Exception as e:
                tech_err = str(e)
                _log.error("[executer] FILE_SOURCE_ERROR: %s", tech_err[:200])
                friendly_err = await _format_error_for_user(tech_err)
                return {"query_result": [], "execution_error": friendly_err, "raw_execution_error": tech_err, "rows_count": 0}

        # connection_pool deliberately skips real pool creation for proxy-backed
        # (Tres) connections — fall back to the remote proxy execution path.
        proxy_connection = await _resolve_tres_proxy_connection(
            conn_id_int if conn_id_int is not None else connection_id
        )
        if proxy_connection is not None:
            try:
                _log.info("[executer] START (tres proxy) sql_len=%d timeout=60s", len(sql))
                rows = await asyncio.wait_for(execute_remote_query(proxy_connection, sql), timeout=60.0)
                rows = convert_decimals_for_json(rows) if rows else []
                await _emit_executer_complete(len(rows))
                _log.info("[executer] SUCCESS (tres proxy) rows=%d", len(rows))
                return {"query_result": rows, "execution_error": None, "rows_count": len(rows)}
            except asyncio.TimeoutError:
                tech_err = "Query timed out after 60 seconds"
                _log.warning("[executer] TIMEOUT (tres proxy): %s", tech_err)
                friendly_err = await _format_error_for_user(tech_err)
                return {"query_result": [], "execution_error": friendly_err, "rows_count": 0}
            except TresProxyError as e:
                tech_err = str(e)
                _log.error("[executer] TRES_PROXY_ERROR: %s", tech_err[:200])
                friendly_err = getattr(e, "user_message", None) or await _format_error_for_user(tech_err)
                return {"query_result": [], "execution_error": friendly_err, "rows_count": 0}
            except Exception as e:
                tech_err = str(e)
                _log.error("[executer] TRES_PROXY_UNEXPECTED_ERROR: %s", tech_err[:200])
                friendly_err = await _format_error_for_user(tech_err)
                return {"query_result": [], "execution_error": friendly_err, "rows_count": 0}

        tech_err = f"No active connection for connection_id={connection_id}"
        _log.error("[executer] CONNECTION_POOL_ERROR: %s", tech_err)
        friendly_err = await _format_error_for_user(tech_err)
        return {"query_result": [], "execution_error": friendly_err, "raw_execution_error": tech_err, "rows_count": 0}

    db_type = pool.get("type") if isinstance(pool, dict) else None

    # Safety net for PostgreSQL mixed-case columns (migrated from MongoDB).
    # The SQL generator is already prompted to double-quote camelCase identifiers;
    # this deterministic pass quotes any it left bare. It is idempotent (already
    # quoted identifiers are skipped) so it can only fix misses, never add errors.
    if db_type == "postgresql":
        try:
            corrected_sql = postprocess_sql(sql, column_context=state.get("column_context"))
            if corrected_sql != sql:
                _log.info("[executer] safety-net quoted mixed-case column identifier(s)")
                sql = corrected_sql
        except Exception as e:
            # Never let the safety net break execution; fall back to the raw SQL.
            _log.warning("[executer] SQL safety-net skipped due to error: %s", e)

    # pools[id] is a dict with "pool" key (shared_entry structure)
    actual_pool = pool.get("pool") if isinstance(pool, dict) else pool

    if actual_pool is None:
        tech_err = f"Pool entry found but no 'pool' key for connection_id={connection_id}"
        _log.error("[executer] POOL_MISSING: %s", tech_err)
        friendly_err = await _format_error_for_user(tech_err)
        return {"query_result": [], "execution_error": friendly_err, "raw_execution_error": tech_err, "rows_count": 0}

    timeout_s = estimate_query_timeout_seconds(sql)
    wait_for_s = timeout_s + _WAIT_FOR_BUFFER_SECONDS
    try:
        _log.info("[executer] START sql_len=%d statement_timeout=%ds", len(sql), timeout_s)
        rows = await asyncio.wait_for(_run_query(actual_pool, sql, timeout_s), timeout=wait_for_s)
        rows = convert_decimals_for_json(rows) if rows else []
        await _emit_executer_complete(len(rows))
        _log.info("[executer] SUCCESS rows=%d", len(rows))
        return {"query_result": rows, "execution_error": None, "raw_execution_error": None, "rows_count": len(rows)}

    except asyncio.TimeoutError:
        tech_err = f"Query timed out after {timeout_s} seconds"
        _log.warning("[executer] TIMEOUT: %s", tech_err)
        friendly_err = await _format_error_for_user(tech_err)
        return {"query_result": [], "execution_error": friendly_err, "raw_execution_error": tech_err, "rows_count": 0}

    except Exception as e:
        tech_err = str(e)
        _log.error("[executer] EXECUTION_ERROR: %s", tech_err[:80])
        friendly_err = await _format_error_for_user(tech_err)
        return {"query_result": [], "execution_error": friendly_err, "raw_execution_error": tech_err, "rows_count": 0}


async def _resolve_tres_proxy_connection(connection_id):
    """Look up ``connection_id`` and return it only if it's Tres-proxy-backed."""
    try:
        async with db_manager.SessionLocal() as db:
            result = await db.execute(select(Connection).where(Connection.id == connection_id))
            connection = result.scalar_one_or_none()
    except Exception as e:
        _log.warning("[executer] Failed to look up connection_id=%s for proxy fallback: %s", connection_id, e)
        return None

    if connection is not None and is_remote_query_proxy_connection(connection):
        return connection
    return None


async def _resolve_file_source_connection(connection_id):
    """Look up ``connection_id`` and return it only for supported file sources."""
    try:
        async with db_manager.SessionLocal() as db:
            result = await db.execute(select(Connection).where(Connection.id == connection_id))
            connection = result.scalar_one_or_none()
    except Exception as e:
        _log.warning("[executer] Failed to look up connection_id=%s for file fallback: %s", connection_id, e)
        return None

    if connection is not None and str(getattr(connection, "type", "")).lower() in {"excel", "gsheet"}:
        return connection
    return None


def _file_query_timeout_seconds(connection: Connection) -> int:
    """Use the connection's bounded query budget, with a safe file default."""
    try:
        timeout_ms = int(getattr(connection, "statement_timeout_ms", 0) or 0)
    except (TypeError, ValueError):
        timeout_ms = 0
    return max(1, min(60, timeout_ms // 1000 if timeout_ms else 15))


def _run_query_sync(pool, sql: str, timeout_seconds: int) -> list:
    with pool.connect() as conn:
        apply_statement_timeout(conn, timeout_seconds)
        result = conn.execute(text(sql))
        cols = list(result.keys())
        return [dict(zip(cols, row)) for row in result.fetchall()]


async def _run_query(pool, sql: str, timeout_seconds: int) -> list:
    return await asyncio.to_thread(_run_query_sync, pool, sql, timeout_seconds)
