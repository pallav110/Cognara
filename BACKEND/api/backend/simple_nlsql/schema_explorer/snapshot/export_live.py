"""Export a live connection catalog into schema.txt."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Sequence

from sqlalchemy import text

from services.schema_cache import (
    _load_all_schemas_bulk,
    info_format_to_ddl,
    normalize_schema_text_to_ddl,
)
from simple_nlsql.schema_explorer.snapshot.store import SchemaSnapshot, write_snapshot_files
from simple_nlsql.schema_explorer.snapshot.table_index import canonical_table_name

_EXPORT_CONCURRENCY = 20
_PROGRESS_EVERY_N = 20
_PROGRESS_INTERVAL_SECONDS = 2.0

ProgressCallback = Callable[[int, int], Awaitable[None] | None]

_CREATE_TABLE_HEADER_RE = re.compile(
    r"^CREATE\s+TABLE\s+"
    r"(?:`(?:[^`]+)`\.)?`[^`]+`"
    r"|^CREATE\s+TABLE\s+(?:\"(?:[^\"]+)\"\.)?\"[^\"]+\""
    r"|^CREATE\s+TABLE\s+[^\s(]+",
    re.IGNORECASE | re.MULTILINE,
)


def _connection_attr(connection: Any, name: str, default: Any = None) -> Any:
    return getattr(connection, name, default)


def _quote_ident(name: str, dialect: str) -> str:
    quote = "`" if dialect == "mysql" else '"'
    escaped = name.replace(quote, "")
    return f"{quote}{escaped}{quote}"


def normalize_create_table_ddl(ddl: str, bare_table_name: str, dialect: str) -> str:
    """Rewrite CREATE TABLE header to a bare, quoted table name and ensure trailing ';'."""
    text_value = (ddl or "").strip()
    if not text_value:
        return ""
    canonical_name = canonical_table_name(bare_table_name)
    normalized = _CREATE_TABLE_HEADER_RE.sub(
        f"CREATE TABLE {_quote_ident(canonical_name, dialect)}",
        text_value,
        count=1,
    )
    if not normalized.rstrip().endswith(";"):
        normalized = normalized.rstrip() + ";"
    return normalized


def _normalize_ddl_fragment(fragment: str, table_name: str, dialect: str) -> str:
    text_value = (fragment or "").strip()
    if not text_value:
        return ""
    if "CREATE TABLE" in text_value.upper():
        return normalize_create_table_ddl(text_value, table_name, dialect)
    converted = normalize_schema_text_to_ddl(text_value, dialect=dialect)
    if "CREATE TABLE" in converted.upper():
        return normalize_create_table_ddl(converted, table_name, dialect)
    return converted


def _engine_from_langchain_db(langchain_db: Any) -> Any:
    engine = getattr(langchain_db, "_engine", None)
    if engine is None:
        raise RuntimeError("LangChain SQLDatabase has no engine for schema export")
    return engine


def _run_show_create_table(engine: Any, table_name: str, db_type: str) -> str | None:
    dialect = db_type.lower()
    if dialect != "mysql":
        return None
    quoted = _quote_ident(table_name, "mysql")
    with engine.connect() as conn:
        row = conn.execute(text(f"SHOW CREATE TABLE {quoted}")).fetchone()
    if not row or len(row) < 2:
        return None
    ddl = str(row[1]).strip()
    return ddl or None


async def _invoke_progress(
    callback: ProgressCallback | None,
    done: int,
    total: int,
) -> None:
    if callback is None:
        return
    result = callback(done, total)
    if asyncio.iscoroutine(result):
        await result


async def _fetch_show_create_parallel(
    engine: Any,
    table_names: list[str],
    dialect: str,
    *,
    on_progress: ProgressCallback | None = None,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    total = len(table_names)
    done_count = 0
    lock = asyncio.Lock()
    last_progress_at = time.monotonic()
    semaphore = asyncio.Semaphore(_EXPORT_CONCURRENCY)

    async def _fetch_one(table_name: str) -> tuple[str, str | None, str | None]:
        nonlocal done_count, last_progress_at
        async with semaphore:
            try:
                raw = await asyncio.to_thread(
                    _run_show_create_table,
                    engine,
                    table_name,
                    dialect,
                )
                if not raw:
                    return (table_name, None, "empty SHOW CREATE result")
                ddl = normalize_create_table_ddl(raw, table_name, dialect)
                if not ddl:
                    return (table_name, None, "empty normalized DDL")
                return (table_name, ddl, None)
            except Exception as exc:
                return (table_name, None, str(exc))
            finally:
                async with lock:
                    done_count += 1
                    now = time.monotonic()
                    if on_progress and (
                        done_count % _PROGRESS_EVERY_N == 0
                        or done_count == total
                        or now - last_progress_at >= _PROGRESS_INTERVAL_SECONDS
                    ):
                        last_progress_at = now
                        await _invoke_progress(on_progress, done_count, total)

    results = await asyncio.gather(*[_fetch_one(name) for name in table_names])
    table_ddls = [(name, ddl) for name, ddl, _ in results if ddl]
    failures = [(name, err) for name, ddl, err in results if not ddl and err]
    return table_ddls, failures


async def _fetch_bulk_information_schema(
    engine: Any,
    table_names: list[str],
    db_type: str,
    dialect: str,
    schema_name: str | None,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    bulk_schemas = await asyncio.to_thread(
        _load_all_schemas_bulk,
        engine,
        db_type,
        schema_name,
    )
    table_ddls: list[tuple[str, str]] = []
    failures: list[tuple[str, str]] = []
    for table_name in table_names:
        info_text = bulk_schemas.get(table_name)
        if not info_text:
            failures.append((table_name, "missing from bulk information_schema result"))
            continue
        ddl = _normalize_ddl_fragment(info_text, table_name, dialect)
        if not ddl:
            failures.append((table_name, "empty bulk DDL fragment"))
            continue
        table_ddls.append((table_name, ddl))
    return table_ddls, failures


async def _fetch_get_table_info_parallel(
    langchain_db: Any,
    table_names: list[str],
    dialect: str,
    *,
    on_progress: ProgressCallback | None = None,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    total = len(table_names)
    done_count = 0
    lock = asyncio.Lock()
    last_progress_at = time.monotonic()
    semaphore = asyncio.Semaphore(_EXPORT_CONCURRENCY)

    async def _fetch_one(table_name: str) -> tuple[str, str | None, str | None]:
        nonlocal done_count, last_progress_at
        async with semaphore:
            try:
                fragment = await asyncio.to_thread(
                    langchain_db.get_table_info,
                    table_names=[table_name],
                )
                ddl = _normalize_ddl_fragment(fragment, table_name, dialect)
                if not ddl:
                    return (table_name, None, "empty schema fragment")
                return (table_name, ddl, None)
            except Exception as exc:
                return (table_name, None, str(exc))
            finally:
                async with lock:
                    done_count += 1
                    now = time.monotonic()
                    if on_progress and (
                        done_count % _PROGRESS_EVERY_N == 0
                        or done_count == total
                        or now - last_progress_at >= _PROGRESS_INTERVAL_SECONDS
                    ):
                        last_progress_at = now
                        await _invoke_progress(on_progress, done_count, total)

    results = await asyncio.gather(*[_fetch_one(name) for name in table_names])
    table_ddls = [(name, ddl) for name, ddl, _ in results if ddl]
    failures = [(name, err) for name, ddl, err in results if not ddl and err]
    return table_ddls, failures


async def fetch_live_table_ddls(
    langchain_db: Any,
    table_names: Sequence[str],
    *,
    db_type: str,
    dialect: str,
    schema_name: str | None = None,
    on_progress: ProgressCallback | None = None,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Fetch authorized table DDL using SHOW CREATE, bulk fallback, then get_table_info."""
    allowed_tables = sorted({canonical_table_name(str(name)) for name in table_names if str(name).strip()})
    allowed_tables = [name for name in allowed_tables if name]
    if not allowed_tables:
        raise ValueError("effective_tables is empty; nothing to export")

    engine = _engine_from_langchain_db(langchain_db)
    db_type_lower = db_type.lower()

    if db_type_lower == "mysql":
        show_ddls, show_failures = await _fetch_show_create_parallel(
            engine,
            allowed_tables,
            dialect,
            on_progress=on_progress,
        )
        if show_ddls:
            return show_ddls, show_failures

        bulk_ddls, bulk_failures = await _fetch_bulk_information_schema(
            engine,
            allowed_tables,
            db_type_lower,
            dialect,
            schema_name,
        )
        if bulk_ddls:
            return bulk_ddls, bulk_failures

        return await _fetch_get_table_info_parallel(
            langchain_db,
            allowed_tables,
            dialect,
            on_progress=on_progress,
        )

    bulk_ddls, bulk_failures = await _fetch_bulk_information_schema(
        engine,
        allowed_tables,
        db_type_lower,
        dialect,
        schema_name,
    )
    if bulk_ddls:
        return bulk_ddls, bulk_failures

    return await _fetch_get_table_info_parallel(
        langchain_db,
        allowed_tables,
        dialect,
        on_progress=on_progress,
    )


def assemble_schema_txt(
    *,
    connection_id: str | int,
    connection_name: str,
    db_type: str,
    host: str,
    database: str,
    table_ddls: Sequence[tuple[str, str]],
) -> str:
    """Build the canonical schema.txt document from per-table DDL fragments."""
    sorted_tables = sorted(table_ddls, key=lambda item: item[0].lower())
    export_date = datetime.now(timezone.utc).isoformat()

    lines = [
        "Database DDL Export",
        "===================",
        f"Connection ID: {connection_id}",
        f"Connection Name: {connection_name}",
        f"Database Type: {db_type}",
        f"Host: {host}",
        f"Database: {database}",
        f"Export Date: {export_date}",
        f"Total Tables: {len(sorted_tables)}",
        "",
        "Table List:",
        "--------------------",
    ]
    for idx, (table_name, _) in enumerate(sorted_tables, start=1):
        lines.append(f"  {idx}. {table_name}")
    lines.append("")

    for table_name, ddl in sorted_tables:
        lines.append(ddl.rstrip())
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


async def export_live_snapshot(
    connection: Any,
    effective_tables: Sequence[str],
    dest_dir: Path,
    *,
    db: Optional[Any] = None,
    user: Optional[Any] = None,
    on_progress: ProgressCallback | None = None,
    catalog_source: str | None = None,
    pin_catalog_id: int | None = None,
    pin_generation: int | None = None,
    pin_snapshot_fingerprint: str | None = None,
    pin_scope_fingerprint: str | None = None,
) -> SchemaSnapshot:
    """Introspect a live connection and write schema.txt + index + meta."""
    from nlsql.agent_core.tools import get_langchain_db
    from services.agent_connection_utils import ensure_connection_pool_and_langchain_db

    allowed_tables = sorted({canonical_table_name(str(name)) for name in effective_tables if str(name).strip()})
    allowed_tables = [name for name in allowed_tables if name]
    if not allowed_tables:
        raise ValueError("effective_tables is empty; nothing to export")

    connection_id = _connection_attr(connection, "id", 0)
    langchain_db = None
    conn_err: str | None = None
    try:
        conn_id_int = int(connection_id)
        langchain_db = get_langchain_db(conn_id_int)
    except (TypeError, ValueError):
        conn_id_int = 0

    if langchain_db is None:
        langchain_db, conn_err = await ensure_connection_pool_and_langchain_db(
            connection,
            db=db,
            user=user,
            lazy_table_reflection=False,
        )
    if langchain_db is None:
        raise RuntimeError(
            conn_err or "Could not build LangChain SQLDatabase for schema export"
        )

    db_type = str(_connection_attr(connection, "type", "mysql") or "mysql").lower()
    dialect = "postgresql" if db_type == "postgresql" else "mysql"
    host = str(_connection_attr(connection, "host", "") or "")
    port = _connection_attr(connection, "port")
    host_display = f"{host}:{port}" if port else host
    database = str(_connection_attr(connection, "database", "") or "")
    connection_name = str(_connection_attr(connection, "name", "") or database or "connection")
    schema_name = _connection_attr(connection, "schema_name")

    table_ddls, failures = await fetch_live_table_ddls(
        langchain_db,
        allowed_tables,
        db_type=db_type,
        dialect=dialect,
        schema_name=schema_name,
        on_progress=on_progress,
    )

    if not table_ddls:
        summary = "; ".join(f"{name}: {error}" for name, error in failures[:3])
        raise RuntimeError(f"Failed to export schema for authorized tables. {summary}")

    schema_text = assemble_schema_txt(
        connection_id=_connection_attr(connection, "id", ""),
        connection_name=connection_name,
        db_type=db_type,
        host=host_display,
        database=database,
        table_ddls=table_ddls,
    )

    company_code = str(_connection_attr(connection, "company_code", "") or "")
    if not company_code and user is not None:
        company_code = str(_connection_attr(user, "company_code", "") or "")

    return write_snapshot_files(
        dest_dir,
        schema_text,
        connection_id=_connection_attr(connection, "id", ""),
        company_code=company_code,
        dialect=dialect,
        database=database,
        connection_name=connection_name,
        host=host_display,
        catalog_source=catalog_source,
        pin_catalog_id=pin_catalog_id,
        pin_generation=pin_generation,
        pin_snapshot_fingerprint=pin_snapshot_fingerprint,
        pin_scope_fingerprint=pin_scope_fingerprint,
    )
