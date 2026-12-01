"""Shared SQL assist helpers for dashboard and report AI (catalog-direct, exec, repair)."""

from __future__ import annotations

import json
import logging
from typing import Any, Literal

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from models import User
from routers.ai_engine import (
    _apply_postgres_casts,
    _execute_sql_for_ai_workflow,
    _sanitize_sql_quoting,
)
from services.llm_provider import get_llm

logger = logging.getLogger(__name__)

AssistSurface = Literal["dashboard", "report"]


def is_mongo_assist_connection(connection: Any) -> bool:
    from simple_nlsql.chat_routing import is_mongo_db_type

    return is_mongo_db_type(str(getattr(connection, "type", "") or ""))


def is_mongo_assist_payload(values: dict[str, Any] | None) -> bool:
    return str((values or {}).get("sql_source") or "").startswith("mongo_")


def mongo_assist_unavailable_payload(
    message: str,
    *,
    reason: str = "mongo_assist_failed",
) -> dict[str, Any]:
    return {
        "final_response": message,
        "generated_sql": "",
        "query_result": [],
        "validation_passed": False,
        "validation_errors": [reason],
        "sql_source": "mongo_assist_error",
    }


def assist_catalog_direct_thinking_message(
    values: dict[str, Any] | None,
    *,
    surface: AssistSurface,
) -> str:
    src = str((values or {}).get("sql_source") or "")
    noun = "chart" if surface == "dashboard" else "report"
    if src == "mongo_kb":
        return f"Generating {noun} MongoDB pipeline from MetaKB catalog..."
    if src == "mongo_jev":
        return f"Generating {noun} MongoDB pipeline from schema snapshot..."
    if src.startswith("mongo_"):
        return f"Running MongoDB analytics for this {noun}..."
    if surface == "dashboard":
        return "Generating chart SQL from MetaKB catalog..."
    return "Generating report SQL from MetaKB catalog..."


def parse_mongo_assist_pipeline(raw: str) -> list[dict[str, Any]]:
    text = (raw or "").strip()
    if not text.startswith("["):
        raise ValueError(
            "MongoDB connections require an aggregation pipeline as a JSON array of stages."
        )
    parsed = json.loads(text)
    if not isinstance(parsed, list) or not parsed:
        raise ValueError("MongoDB pipeline must be a non-empty JSON array.")
    return parsed


async def user_for_stream_turn(db: AsyncSession, user_id: int) -> User:
    """Load User on the SSE turn session (auth Depends session may be closed)."""
    if user_id <= 0:
        raise HTTPException(status_code=401, detail="User not found")
    row = await db.get(User, user_id)
    if row is None:
        raise HTTPException(status_code=401, detail="User not found")
    return row


def resolve_assist_company_code(user: User | None, connection: Any) -> str:
    return str(
        getattr(connection, "company_code", None)
        or (getattr(user, "company_id", None) if user else None)
        or ""
    )


def is_assist_schema_snapshot_blocked(
    final_response: str,
    *,
    grounding_failure: dict | None = None,
    schema_explorer_blocked: bool = False,
) -> bool:
    """True when Jev/catalog path failed because schema snapshot is not ready."""
    failure_code = str((grounding_failure or {}).get("code") or "")
    message = (final_response or "").lower()
    return (
        failure_code == "SCHEMA_CATALOG_UNAVAILABLE"
        or bool(schema_explorer_blocked)
        or "schema snapshot" in message
    )


async def resolve_assist_jev_fallback_routing(
    *,
    db: AsyncSession,
    connection: Any,
    company_code: str,
    query: str,
    effective_tables: list[str],
    available_tables: list[str],
    log_prefix: str = "ASSIST",
) -> dict[str, Any]:
    """KB readiness + direct Jev-Luna fallback routing (parity with nlsql/router.py)."""
    from nlsql.agent_core.tools import get_langchain_db
    from nlsql.fallback.catalog_handoff import direct_fallback_catalog_state
    from nlsql.fallback.fresh_reset import fresh_query_fallback_defaults
    from nlsql.fallback.readiness_bypass import should_direct_simple_nlsql_fallback

    conn_id_int = int(getattr(connection, "id", 0) or 0)
    langchain_db = get_langchain_db(conn_id_int)
    sql_dialect = (
        str(getattr(langchain_db, "dialect", "mysql") or "mysql").lower()
        if langchain_db
        else "mysql"
    )
    db_type = str(getattr(connection, "type", sql_dialect) or sql_dialect).lower()

    catalog_readiness = None
    catalog_snapshot = None
    catalog_pins: dict[str, Any] = {}
    direct_simple_nlsql_fallback = False
    direct_fallback_reason = ""
    answer_authority = "approved"

    if company_code and conn_id_int > 0:
        try:
            from simple_nlsql.catalog_resolve import (
                catalog_unavailable_message,
                resolve_catalog_context,
            )

            catalog_readiness, catalog_snapshot, catalog_pins = await resolve_catalog_context(
                db,
                company_code=company_code,
                connection_id=conn_id_int,
                effective_tables=list(effective_tables or []),
                blocked_message=catalog_unavailable_message(getattr(connection, "type", None)),
            )
        except Exception as exc:
            logger.warning(
                "[%s] catalog resolve failed connection=%s: %s",
                log_prefix,
                conn_id_int,
                exc,
            )

        try:
            from knowledge_base.governance.readiness_service import (
                classify_query_needs_analytics_lite,
                compute_connection_readiness,
                gate_nlsql_allowed,
            )

            readiness = await compute_connection_readiness(
                db,
                company_code=company_code,
                connection_id=conn_id_int,
            )
            needs_analytics = await classify_query_needs_analytics_lite(query)
            allowed, block_reasons = gate_nlsql_allowed(
                readiness,
                needs_analytics=needs_analytics,
            )
            fallback_reasons: list[str] = []
            if not allowed:
                fallback_reasons = (
                    list(block_reasons)
                    or list(readiness.blocking_reasons or [])
                    or ["NOT_READY"]
                )
            if should_direct_simple_nlsql_fallback(
                readiness,
                block_reasons=fallback_reasons,
                catalog_pins=catalog_pins,
                company_code=company_code,
                connection_id=conn_id_int,
                spice_group_federation=False,
            ):
                direct_simple_nlsql_fallback = True
                direct_fallback_reason = "kb_unpublished"
                answer_authority = "provisional_schema"
                logger.info(
                    "[%s] KB not ready — routing to Jev-Luna fallback "
                    "(connection=%s reasons=%s tables=%d allowed=%s)",
                    log_prefix,
                    conn_id_int,
                    fallback_reasons or block_reasons,
                    len(effective_tables or []),
                    allowed,
                )
        except Exception as exc:
            logger.warning(
                "[%s] readiness gate failed connection=%s: %s",
                log_prefix,
                conn_id_int,
                exc,
                exc_info=True,
            )

    catalog_state = (
        direct_fallback_catalog_state(
            catalog_pins,
            direct_fallback_reason=direct_fallback_reason,
        )
        if direct_simple_nlsql_fallback
        else catalog_pins
    )

    return {
        "db_type": db_type,
        "sql_dialect": sql_dialect,
        "catalog_readiness": catalog_readiness,
        "catalog_snapshot": catalog_snapshot,
        "catalog_pins": catalog_state,
        "direct_simple_nlsql_fallback": direct_simple_nlsql_fallback,
        "direct_fallback_reason": direct_fallback_reason,
        "answer_authority": answer_authority,
        "fallback_defaults": fresh_query_fallback_defaults(
            effective_tables=list(effective_tables or []),
            available_tables=list(available_tables or effective_tables or []),
            db_type=db_type,
            sql_dialect=sql_dialect,
        ),
    }


async def try_assist_catalog_sql(
    *,
    surface: AssistSurface,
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
) -> dict[str, Any] | None:
    """SQL MetaKB catalog-direct or Mongo mongo_kb/mongo_jev; None → fall back to nlsql graph (SQL only)."""
    from simple_nlsql.chat_routing import is_mongo_db_type
    from simple_nlsql.settings import (
        DASHBOARD_CATALOG_DIRECT_ENABLED,
        REPORT_CATALOG_DIRECT_ENABLED,
    )
    from simple_nlsql.stream_session import run_assist_catalog_turn, run_assist_mongo_turn

    enabled = (
        DASHBOARD_CATALOG_DIRECT_ENABLED
        if surface == "dashboard"
        else REPORT_CATALOG_DIRECT_ENABLED
    )
    if not enabled:
        return None

    db_type = str(getattr(connection, "type", "") or "").strip().lower()
    if is_mongo_db_type(db_type):
        result = await run_assist_mongo_turn(
            surface=surface,
            db=db,
            connection=connection,
            company_code=company_code,
            query=query,
            prior_sql=(prior_sql or "").strip(),
            effective_tables=effective_tables,
            chat_history=chat_history,
            user_name=user_name,
            user_tz=user_tz,
            user_localtime=user_localtime,
        )
        if result is not None:
            return result
        return mongo_assist_unavailable_payload(
            "Mongo analytics could not complete. Please retry after connection sync.",
            reason="mongo_assist_exception",
        )

    result = await run_assist_catalog_turn(
        db=db,
        connection=connection,
        company_code=company_code,
        query=query,
        prior_sql=(prior_sql or "").strip(),
        effective_tables=effective_tables,
        chat_history=chat_history,
        user_name=user_name,
        user_tz=user_tz,
        user_localtime=user_localtime,
    )
    if result is None:
        return None
    sql = (result.get("generated_sql") or "").strip()
    if not sql:
        # Mongo assist may return a user-facing error without pipeline JSON.
        if str(result.get("sql_source") or "").startswith("mongo_"):
            return result
        return None
    return result


def tables_referenced_in_sql(sql: str) -> list[str]:
    if not (sql or "").strip():
        return []
    try:
        import sqlglot
        from sqlglot import exp

        tree = sqlglot.parse_one(sql, read="mysql")
        names: list[str] = []
        seen: set[str] = set()
        for table_expr in tree.find_all(exp.Table):
            name = str(table_expr.name or "").strip()
            if table_expr.db:
                name = f"{table_expr.db}.{name}"
            key = name.lower()
            if name and key not in seen:
                seen.add(key)
                names.append(name)
        return names
    except Exception:
        return []


def _filter_column_context_to_tables(
    column_context: dict[str, list[str]],
    table_names: list[str],
) -> dict[str, list[str]]:
    if not column_context or not table_names:
        return dict(column_context or {})
    wanted = {t.lower() for t in table_names}
    wanted |= {t.rsplit(".", 1)[-1].lower() for t in table_names}
    out: dict[str, list[str]] = {}
    for key, cols in column_context.items():
        bare = key.rsplit(".", 1)[-1].lower()
        if key.lower() in wanted or bare in wanted:
            out[key] = list(cols or [])
    return out or dict(column_context)


def column_context_from_live_db(
    connection_id: int,
    table_names: list[str],
) -> dict[str, list[str]]:
    from nlsql.agent_core.tools import get_langchain_db, parse_column_map_from_ddl

    db_tool = get_langchain_db(connection_id)
    if not db_tool or not table_names:
        return {}
    usable_map = {
        str(t).lower(): str(t) for t in (db_tool.get_usable_table_names() or [])
    }
    out: dict[str, list[str]] = {}
    for ref in table_names:
        bare = ref.rsplit(".", 1)[-1]
        actual = usable_map.get(ref.lower()) or usable_map.get(bare.lower()) or bare
        try:
            ddl = db_tool.get_table_info(table_names=[actual])
            parsed = parse_column_map_from_ddl(ddl)
            for key, cols in parsed.items():
                if cols:
                    out[key] = cols
        except Exception:
            continue
    return out


async def assist_column_context_for_sql(
    *,
    db: AsyncSession,
    connection: Any,
    company_code: str,
    sql: str,
    effective_tables: list[str] | None,
    log_prefix: str = "ASSIST_SQL",
) -> dict[str, list[str]]:
    from simple_nlsql.catalog_resolve import catalog_unavailable_message, resolve_catalog_context
    from simple_nlsql.sql.catalog_context import build_column_context

    referenced = tables_referenced_in_sql(sql)
    ctx: dict[str, list[str]] = {}
    try:
        _, snapshot, _pins = await resolve_catalog_context(
            db,
            company_code=str(company_code or ""),
            connection_id=int(connection.id),
            effective_tables=list(effective_tables or []),
            blocked_message=catalog_unavailable_message(getattr(connection, "type", None)),
        )
        ctx = build_column_context(snapshot) or {}
    except Exception as exc:
        logger.warning("[%s] column_context catalog load failed: %s", log_prefix, exc)

    if ctx and referenced:
        ctx = _filter_column_context_to_tables(ctx, referenced)
    if not ctx and referenced:
        ctx = column_context_from_live_db(int(connection.id), referenced)
    elif referenced:
        live = column_context_from_live_db(int(connection.id), referenced)
        for key, cols in live.items():
            if key not in ctx or len(ctx.get(key) or []) < len(cols):
                ctx[key] = cols
    return ctx


def format_column_context_for_prompt(
    column_context: dict[str, list[str]],
    *,
    max_cols: int = 40,
) -> str:
    if not column_context:
        return ""
    lines = ["Allowed columns (use only these names; do not invent columns):"]
    for table, cols in sorted(column_context.items()):
        if not cols:
            continue
        sample = cols[:max_cols]
        suffix = " …" if len(cols) > max_cols else ""
        lines.append(f"- {table}: {', '.join(sample)}{suffix}")
    return "\n".join(lines) if len(lines) > 1 else ""


async def repair_assist_sql(
    *,
    failed_sql: str,
    prior_sql: str,
    user_query: str,
    column_context: dict[str, list[str]],
    connection_type: str,
    exec_error: str,
) -> str:
    from nlsql.prompts_v2 import SQL_MODIFIER_SYSTEM_PROMPT
    from simple_nlsql.sql.guardrails import build_unknown_column_repair_hint

    dialect = "postgres" if connection_type == "postgresql" else "mysql"
    schema_block = format_column_context_for_prompt(column_context)
    hint = build_unknown_column_repair_hint(
        failed_sql,
        [],
        column_context,
        dialect,
    )
    llm = get_llm()
    user_content = (
        f"Prior SQL:\n{prior_sql.strip()}\n\n"
        f"Failed modified SQL:\n{failed_sql.strip()}\n\n"
        f"Database error:\n{exec_error.strip()}\n\n"
        f"User request: {user_query.strip()}\n\n"
    )
    if schema_block:
        user_content += f"{schema_block}\n\n"
    if hint:
        user_content += f"Repair hint: {hint}\n\n"
    user_content += (
        "Return ONLY the corrected read-only SQL (SELECT or WITH ... SELECT). "
        "For calendar year filters prefer YEAR(<date_column>) = <year> or a bounded date range "
        "on an existing date/timestamp column from the list above."
    )
    response = await llm.ainvoke([
        {"role": "system", "content": SQL_MODIFIER_SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ])
    repaired = (response.content or "").strip()
    for fence in ("```sql", "```SQL", "```"):
        repaired = repaired.replace(fence, "").strip()
    if repaired.upper().startswith(("SELECT", "WITH")):
        return repaired
    return ""


def prepare_assist_sql_for_exec(generated_sql: str, connection_type: str) -> str:
    clean = _sanitize_sql_quoting(generated_sql, connection_type)
    if connection_type == "postgresql":
        clean = _apply_postgres_casts(clean)
    return clean


def safe_assist_exec_error_message(exc: Exception) -> str:
    raw = str(exc).strip()
    lowered = raw.lower()
    if "syntax" in lowered or "parse" in lowered:
        return "The generated SQL was not valid for this database. Try rephrasing the filter or metric."
    if "unknown column" in lowered:
        return "The query referenced a column that does not exist. Try naming the field or year explicitly."
    if "timeout" in lowered:
        return "The query timed out. Try a simpler filter."
    if raw and len(raw) < 220 and "api_key" not in lowered:
        return f"Database query failed. ({raw[:200]})"
    return "Database query failed. Please try a different question."


async def execute_assist_sql(
    *,
    db: AsyncSession,
    workflow_user: User,
    connection: Any,
    schema_to_use: str | None,
    generated_sql: str,
    connection_type: str,
    workflow_name: str,
    mongo_collection: str | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Run assist SQL or Mongo pipeline JSON; retry raw generated SQL if sanitized form fails."""
    conn_type = str(connection_type or "").strip().lower()
    if conn_type in {"mongodb", "mongo"}:
        return await _execute_assist_mongo_pipeline(
            db=db,
            connection=connection,
            pipeline_json=generated_sql,
            mongo_collection=mongo_collection,
        )

    candidates: list[str] = []
    clean = prepare_assist_sql_for_exec(generated_sql, connection_type)
    if clean:
        candidates.append(clean)
    raw = (generated_sql or "").strip()
    if raw and raw not in candidates:
        candidates.append(raw)

    last_err: Exception | None = None
    for sql_attempt in candidates:
        try:
            rows = await _execute_sql_for_ai_workflow(
                db=db,
                current_user=workflow_user,
                connection=connection,
                sql_query=sql_attempt,
                workflow_name=workflow_name,
                schema_to_use=schema_to_use,
            )
            return list(rows or []), sql_attempt
        except Exception as exc:
            last_err = exc
    assert last_err is not None
    raise last_err


async def _execute_assist_mongo_pipeline(
    *,
    db: AsyncSession,
    connection: Any,
    pipeline_json: str,
    mongo_collection: str | None,
) -> tuple[list[dict[str, Any]], str]:
    from core.connection_pool import connection_pool
    from simple_nlsql.mongo.catalog_context import catalog_collection_names
    from simple_nlsql.mongo.executor import execute_mongo_pipeline
    from simple_nlsql.mongo.stream import recall_mongo_collection

    parsed = parse_mongo_assist_pipeline(pipeline_json)
    conn_id = int(getattr(connection, "id", 0) or 0)

    allowed: set[str] = set()
    try:
        from simple_nlsql.catalog_resolve import resolve_catalog_context

        company_code = str(getattr(connection, "company_code", "") or "")
        _readiness, snapshot, _pins = await resolve_catalog_context(
            db,
            company_code=company_code,
            connection_id=conn_id,
            effective_tables=[],
        )
        allowed = catalog_collection_names(snapshot)
    except Exception as exc:
        logger.warning("[ASSIST_SQL] mongo catalog collections load failed: %s", exc)

    collection = (mongo_collection or "").strip()
    if not collection and len(allowed) == 1:
        collection = next(iter(allowed))
    if not collection:
        recalled = await recall_mongo_collection(conn_id)
        if recalled and (not allowed or recalled in allowed):
            collection = recalled
    if not collection:
        raise ValueError(
            "mongo_collection could not be resolved for this pipeline. "
            "Regenerate the chart or report query on this connection."
        )

    if conn_id not in connection_pool.pools:
        connection_details = {
            "type": connection.type,
            "host": connection.host,
            "port": connection.port,
            "database": connection.database,
            "username": connection.username,
            "encrypted_password": connection.encrypted_password,
        }
        established = await connection_pool.establish_connection(conn_id, connection_details)
        if not established:
            raise ConnectionError("Failed to establish MongoDB connection pool.")

    pool_info = connection_pool.pools[conn_id]["pool"]
    timeout_ms = int(getattr(connection, "statement_timeout_ms", None) or 30_000)
    _collection, guarded_pipeline, _columns, rows = await execute_mongo_pipeline(
        pool_info,
        database_name=str(getattr(connection, "database", "") or ""),
        collection_name=collection,
        pipeline=parsed,
        allowed_collections=allowed or None,
        max_time_ms=timeout_ms,
    )
    normalized = json.dumps(guarded_pipeline, default=str)
    return list(rows or []), normalized
