"""Execute guarded SQL against the connection pool."""

from __future__ import annotations

import asyncio

from sqlalchemy import text

from simple_nlsql.sql.tracing import traceable
from utils.query_timeout import apply_statement_timeout, estimate_query_timeout_seconds
from utils.report_helpers import convert_decimals_for_json


def _run_query_sync(pool, sql: str, timeout_seconds: int) -> tuple[list[str], list[dict]]:
    with pool.connect() as conn:
        apply_statement_timeout(conn, timeout_seconds)
        result = conn.execute(text(sql))
        cols = list(result.keys())
        rows = [dict(zip(cols, row)) for row in result.fetchall()]
        return cols, rows


@traceable(name="sql_catalog_execute", run_type="tool")
async def run_sql_query(
    pool_entry: dict,
    sql: str,
) -> tuple[list[str], list[dict]]:
    actual_pool = pool_entry.get("pool") if isinstance(pool_entry, dict) else pool_entry
    if actual_pool is None:
        raise RuntimeError("No database pool available for this connection.")

    timeout_s = estimate_query_timeout_seconds(sql)
    cols, rows = await asyncio.to_thread(_run_query_sync, actual_pool, sql, timeout_s)
    safe_rows = convert_decimals_for_json(rows) if rows else []
    return cols, safe_rows if isinstance(safe_rows, list) else rows
