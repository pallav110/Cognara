"""Stage 0 connection preflight and immutable capability profiles."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from datetime import timedelta, timezone
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import KB_PREFLIGHT_TIMEOUT_SECONDS, KB_PREFLIGHT_TTL_SECONDS
from core.connection_pool import _mysql_statement_timeout_command, connection_pool
from knowledge_base.governance.utils import canonical_json, safe_json_loads, utcnow
from knowledge_base.hitl.schemas import Stage0CapabilityProfile
from models import Connection, KBConnectionCapabilityProfile, User
from services.chart_refresh_connection_skip import classify_refresh_error


logger = logging.getLogger(__name__)


FILE_SOURCE_DIALECTS = frozenset({"excel", "gsheet"})


def _required_metadata_access_keys(connection: Any) -> tuple[str, ...]:
    """Return the source facts a Stage 0 profile must prove.

    A spreadsheet has real table/column metadata after parsing but does not
    have relational catalog keys.  Requiring a fictitious foreign-key probe
    would make every valid CSV/XLSX/Google Sheet fail the governed flow.
    """
    source_type = str(getattr(connection, "type", "") or "").lower()
    if source_type in FILE_SOURCE_DIALECTS:
        return ("tables", "columns")
    if source_type == "mongodb":
        return ("tables", "columns")
    return ("tables", "columns", "keys")


class CapabilityProfileRequiredError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def connection_config_fingerprint(connection: Any) -> str:
    """Hash every connection setting that can invalidate a preflight, without storing secrets."""
    payload = {
        "type": str(getattr(connection, "type", "") or "").strip().lower(),
        "host": str(getattr(connection, "host", "") or "").strip().lower(),
        "port": getattr(connection, "port", None),
        "database": str(getattr(connection, "database", "") or "").strip(),
        "username": str(getattr(connection, "username", "") or "").strip(),
        "credential_hash": hashlib.sha256(
            str(getattr(connection, "encrypted_password", "") or "").encode("utf-8")
        ).hexdigest(),
        "schema_name": str(getattr(connection, "schema_name", "") or "").strip(),
        "ssl_mode": str(getattr(connection, "ssl_mode", "prefer") or "prefer").strip().lower(),
        "is_read_only": bool(getattr(connection, "is_read_only", False)),
        "statement_timeout_ms": int(
            getattr(connection, "statement_timeout_ms", 30000) or 30000
        ),
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _connection_details(connection: Any) -> dict[str, Any]:
    return {
        "type": connection.type,
        "host": connection.host,
        "port": connection.port,
        "database": connection.database,
        "username": connection.username,
        "encrypted_password": connection.encrypted_password,
        "schema_name": getattr(connection, "schema_name", None),
        "ssl_mode": getattr(connection, "ssl_mode", "prefer") or "prefer",
        "is_read_only": True,
        "statement_timeout_ms": int(
            getattr(connection, "statement_timeout_ms", 30000) or 30000
        ),
    }


def _query_succeeds(pool_conn: Any, sql: str, params: dict[str, Any]) -> bool:
    try:
        pool_conn.execute(text(sql), params)
        return True
    except Exception:
        return False


def _query_has_row(pool_conn: Any, sql: str, params: dict[str, Any]) -> bool:
    try:
        return pool_conn.execute(text(sql), params).first() is not None
    except Exception:
        return False


def _safe_diagnostic(error: BaseException) -> str:
    if isinstance(error, (asyncio.TimeoutError, TimeoutError)):
        return "Connection verification timed out."
    message = classify_refresh_error(error).safe_message
    return message if message != "Chart refresh failed" else "Connection verification failed."


def _probe_relational_pool(connection: Any, pool_info: dict[str, Any]) -> dict[str, Any]:
    dialect = str(pool_info.get("type") or connection.type or "").lower()
    timeout_ms = max(1, int(getattr(connection, "statement_timeout_ms", 30000) or 30000))
    result = {
        "server_version": None,
        "read_only_verified": False,
        "supports_source_comments": False,
        "supports_statement_timeout": False,
        "metadata_access": {"tables": False, "columns": False, "keys": False, "comments": False},
    }

    with pool_info["pool"].connect() as pool_conn:
        pool_conn.execute(text("SELECT 1"))

        if dialect == "mysql":
            version = pool_conn.execute(text("SELECT VERSION()")).scalar()
            result["server_version"] = str(version or "")[:128] or None
            try:
                read_only = pool_conn.execute(
                    text("SELECT @@session.transaction_read_only")
                ).scalar()
            except Exception:
                read_only = pool_conn.execute(text("SELECT @@session.tx_read_only")).scalar()
            result["read_only_verified"] = str(read_only).strip().lower() in {
                "1", "on", "true",
            }
            schema_params = {"schema": connection.database}
            result["metadata_access"]["tables"] = _query_has_row(
                pool_conn,
                "SELECT TABLE_NAME FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA=:schema LIMIT 1",
                schema_params,
            )
            result["metadata_access"]["columns"] = _query_has_row(
                pool_conn,
                "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=:schema LIMIT 1",
                schema_params,
            )
            result["metadata_access"]["keys"] = _query_succeeds(
                pool_conn,
                "SELECT CONSTRAINT_NAME FROM information_schema.KEY_COLUMN_USAGE "
                "WHERE CONSTRAINT_SCHEMA=:schema LIMIT 1",
                schema_params,
            )
            result["metadata_access"]["comments"] = _query_succeeds(
                pool_conn,
                "SELECT TABLE_COMMENT FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA=:schema LIMIT 1",
                schema_params,
            )
            result["supports_source_comments"] = result["metadata_access"]["comments"]
            try:
                pool_conn.execute(
                    text(_mysql_statement_timeout_command(version, timeout_ms))
                )
                result["supports_statement_timeout"] = True
            except Exception:
                result["supports_statement_timeout"] = False

        elif dialect == "postgresql":
            version = pool_conn.execute(text("SHOW server_version")).scalar()
            result["server_version"] = str(version or "")[:128] or None
            read_only = pool_conn.execute(text("SHOW transaction_read_only")).scalar()
            result["read_only_verified"] = str(read_only).strip().lower() in {
                "1", "on", "true",
            }
            schema = str(getattr(connection, "schema_name", None) or "").strip()
            schema_params = {"schema": schema}
            table_filter = (
                "table_schema=:schema"
                if schema
                else "table_schema NOT IN ('information_schema','pg_catalog')"
            )
            catalog_filter = (
                "n.nspname=:schema"
                if schema
                else "n.nspname NOT IN ('information_schema','pg_catalog')"
            )
            result["metadata_access"]["tables"] = _query_has_row(
                pool_conn,
                "SELECT table_name FROM information_schema.tables "
                f"WHERE {table_filter} LIMIT 1",
                schema_params,
            )
            result["metadata_access"]["columns"] = _query_has_row(
                pool_conn,
                "SELECT column_name FROM information_schema.columns "
                f"WHERE {table_filter} LIMIT 1",
                schema_params,
            )
            result["metadata_access"]["keys"] = _query_succeeds(
                pool_conn,
                "SELECT constraint_name FROM information_schema.table_constraints "
                f"WHERE {table_filter} LIMIT 1",
                schema_params,
            )
            result["metadata_access"]["comments"] = _query_succeeds(
                pool_conn,
                "SELECT pg_catalog.obj_description(c.oid, 'pg_class') "
                "FROM pg_catalog.pg_class c "
                "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
                f"WHERE {catalog_filter} LIMIT 1",
                schema_params,
            )
            result["supports_source_comments"] = result["metadata_access"]["comments"]
            try:
                pool_conn.execute(text(f"SET statement_timeout = {timeout_ms}"))
                pool_conn.execute(text("SHOW statement_timeout"))
                result["supports_statement_timeout"] = True
            except Exception:
                result["supports_statement_timeout"] = False

    return result


def _probe_mongodb_pool(connection: Any, pool_info: dict[str, Any]) -> dict[str, Any]:
    """Bounded Mongo probes for Stage 0 (collections + sampled fields)."""
    dialect = str(pool_info.get("type") or connection.type or "").lower()
    if dialect != "mongodb":
        raise ValueError("expected mongodb pool")

    client = pool_info["pool"]
    result = {
        "server_version": None,
        "read_only_verified": False,
        "supports_source_comments": False,
        "supports_statement_timeout": False,
        "metadata_access": {"tables": False, "columns": False, "keys": False, "comments": False},
    }

    client.admin.command("ping")
    build_info = client.admin.command("buildInfo")
    result["server_version"] = str(build_info.get("version") or "")[:128] or None
    # MongoDB has no SQL-style session read_only variable; Stage 0 trusts the connection flag
    # (also required before this probe runs) plus successful bounded metadata reads.
    result["read_only_verified"] = bool(getattr(connection, "is_read_only", False))

    database_name = str(getattr(connection, "database", "") or "").strip()
    if database_name:
        db = client[database_name]
        from metakb.drivers.mongo.sampling import list_authorized_collection_names

        collection_names = list_authorized_collection_names(db)
        result["metadata_access"]["tables"] = bool(collection_names)
        for collection_name in collection_names[:10]:
            collection = db[collection_name]
            if collection.find_one(projection={"_id": 1}) is not None:
                result["metadata_access"]["columns"] = True
                break
            if collection.estimated_document_count() > 0:
                result["metadata_access"]["columns"] = True
                break

    result["timeout_strategy"] = "application_timeout"
    return result


async def _probe_proxy(
    db: AsyncSession,
    connection: Any,
    owner: User,
) -> tuple[dict[str, Any], dict[str, Any]]:
    from services.connection_metadata_service import ensure_connection_table_metadata
    from services.tres_proxy import (
        execute_remote_query,
        probe_remote_proxy_connection,
    )

    timeout = float(KB_PREFLIGHT_TIMEOUT_SECONDS)
    await probe_remote_proxy_connection(connection, timeout_seconds=timeout)
    version_rows = await asyncio.wait_for(
        execute_remote_query(connection, "SELECT VERSION() AS server_version"), timeout
    )
    grants_rows = await asyncio.wait_for(
        execute_remote_query(connection, "SHOW GRANTS FOR CURRENT_USER()"), timeout
    )
    granted_privileges: set[str] = set()
    for row in grants_rows:
        for value in row.values():
            prefix = str(value).upper().split(" ON ", 1)[0]
            prefix = prefix.removeprefix("GRANT ")
            granted_privileges.update(
                item.strip() for item in prefix.split(",") if item.strip()
            )
    write_privileges = {
        "INSERT", "UPDATE", "DELETE", "CREATE", "DROP", "ALTER", "INDEX",
        "REFERENCES", "TRIGGER", "EXECUTE", "ALL PRIVILEGES",
    }
    read_only_verified = (
        "SELECT" in granted_privileges
        and granted_privileges.isdisjoint(write_privileges)
    )
    await asyncio.wait_for(
        execute_remote_query(
            connection,
            "SELECT CONSTRAINT_NAME FROM information_schema.KEY_COLUMN_USAGE LIMIT 1",
        ),
        timeout,
    )
    await asyncio.wait_for(
        execute_remote_query(
            connection,
            "SELECT COLUMN_NAME, COLUMN_COMMENT FROM information_schema.COLUMNS LIMIT 1",
        ),
        timeout,
    )

    metadata = await asyncio.wait_for(
        ensure_connection_table_metadata(
            db,
            user=owner,
            connection=connection,
            force_refresh=True,
        ),
        timeout,
    )
    tables = metadata.get("tables") or []
    first_version = version_rows[0] if version_rows else {}
    return {
        "server_version": str(
            first_version.get("server_version") or first_version.get("VERSION()") or ""
        )[:128] or None,
        "read_only_verified": read_only_verified,
        "supports_source_comments": True,
        "supports_statement_timeout": False,
        "metadata_access": {
            "tables": bool(tables),
            "columns": any((table.get("schema_info") or {}).get("columns") for table in tables),
            "keys": True,
            "comments": True,
        },
    }, metadata


async def _persist_profile(
    db: AsyncSession,
    *,
    connection_id: int,
    expected_fingerprint: str,
    profile_values: dict[str, Any],
) -> Stage0CapabilityProfile:
    connection_id = int(profile_values["connection_id"])
    locked = (
        await db.execute(
            select(Connection)
            .where(Connection.id == connection_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    if connection_config_fingerprint(locked) != expected_fingerprint:
        profile_values.update({
            "status": "blocking",
            "blocking_reason": "connection_changed_during_preflight",
            "connection_health": "blocking",
            "diagnostic": "Connection settings changed during verification; run preflight again.",
        })

    profile = Stage0CapabilityProfile.model_validate(profile_values)
    db.add(KBConnectionCapabilityProfile(
        profile_id=profile.profile_id,
        profile_version=profile.profile_version,
        company_code=profile.company_code,
        connection_id=profile.connection_id,
        created_by=profile.created_by,
        status=profile.status,
        blocking_reason=profile.blocking_reason,
        profile_json=canonical_json(profile.model_dump(mode="json")),
        verified_at=profile.verified_at,
        expires_at=profile.expires_at,
        created_at=profile.verified_at,
    ))
    await db.commit()
    metadata = profile.metadata_access
    logger.info(
        "KB_PREFLIGHT_PERSISTED connection_id=%s profile_id=%s status=%s "
        "blocking_reason=%s dialect=%s read_only_verified=%s metadata_ready=%s "
        "supports_statement_timeout=%s",
        profile.connection_id,
        profile.profile_id,
        profile.status,
        profile.blocking_reason,
        profile.dialect,
        profile.read_only_verified,
        all(getattr(metadata, key) for key in ("tables", "columns", "keys")),
        profile.supports_statement_timeout,
    )
    return profile


async def run_connection_preflight(
    db: AsyncSession,
    *,
    connection: Connection,
    current_user: User,
    company_code: str,
) -> Stage0CapabilityProfile:
    """Run bounded, read-only source probes and persist their immutable result."""
    from services.connection_metadata_service import ensure_connection_table_metadata
    from services.tres_proxy import is_remote_query_proxy_connection

    now = utcnow()
    conn_id = int(connection.id)
    fingerprint = connection_config_fingerprint(connection)
    dialect = str(connection.type or "").strip().lower()
    if dialect == "postgres":
        dialect = "postgresql"
    values: dict[str, Any] = {
        "profile_id": f"cap_{uuid.uuid4().hex[:20]}",
        "company_code": company_code,
        "connection_id": conn_id,
        "created_by": current_user.id,
        "verified_at": now,
        "expires_at": now + timedelta(seconds=KB_PREFLIGHT_TTL_SECONDS),
        "connection_config_fingerprint": fingerprint,
        "status": "blocking",
        "blocking_reason": None,
        "dialect": dialect,
        "server_version": None,
        "read_only_verified": False,
        "supports_source_comments": False,
        "supports_statement_timeout": False,
        "timeout_strategy": "application_timeout",
        "metadata_access": {"tables": False, "columns": False, "keys": False, "comments": False},
        "connection_health": "blocking",
        "probe_details": {
            "reachability": "not_run",
            "read_only": "not_run",
            "metadata": "not_run",
            "timeout": "not_run",
        },
        "diagnostic": None,
    }
    logger.info(
        "KB_PREFLIGHT_START connection_id=%s dialect=%s timeout_seconds=%s",
        connection.id,
        dialect,
        KB_PREFLIGHT_TIMEOUT_SECONDS,
    )

    if dialect in FILE_SOURCE_DIALECTS:
        try:
            from services.connection_metadata_service import (
                refresh_connection_table_metadata_from_source,
            )
            from services.duckdb_source_executor import execute_query, source_from_connection

            # Refreshing parses the source and atomically writes its governed
            # table metadata.  A separate bounded SELECT proves that the same
            # source can be read through the execution path used by KB workers.
            metadata = await asyncio.wait_for(
                refresh_connection_table_metadata_from_source(
                    db,
                    user=current_user,
                    connection=connection,
                ),
                timeout=float(KB_PREFLIGHT_TIMEOUT_SECONDS),
            )
            tables = list(metadata.get("tables") or [])
            def _table_has_columns(table: Any) -> bool:
                if not isinstance(table, dict):
                    return False
                schema_info = table.get("schema_info")
                columns = (
                    schema_info.get("columns")
                    if isinstance(schema_info, dict)
                    else table.get("columns")
                )
                return bool(columns)

            has_columns = any(_table_has_columns(table) for table in tables)
            source = source_from_connection(connection)
            await asyncio.wait_for(
                asyncio.to_thread(
                    execute_query,
                    "SELECT 1 AS source_readable",
                    source,
                    max(1, int(KB_PREFLIGHT_TIMEOUT_SECONDS)),
                ),
                timeout=float(KB_PREFLIGHT_TIMEOUT_SECONDS),
            )
            values.update({
                "dialect": "duckdb",
                "server_version": "duckdb-file-source",
                "read_only_verified": True,
                "supports_source_comments": bool(
                    any(isinstance(table, dict) and table.get("description") for table in tables)
                ),
                # Query timeouts are enforced by the bounded DuckDB execution
                # wrapper rather than a source-server session variable.
                "supports_statement_timeout": False,
                "timeout_strategy": "application_timeout",
                "metadata_access": {
                    "tables": bool(tables),
                    "columns": has_columns,
                    "keys": False,
                    "comments": bool(
                        any(isinstance(table, dict) and table.get("description") for table in tables)
                    ),
                },
                "connection_health": "ready" if tables and has_columns else "blocking",
                "probe_details": {
                    "reachability": "passed",
                    "read_only": "passed",
                    "metadata": "passed" if tables and has_columns else "failed",
                    "timeout": "fallback",
                },
            })
            if tables and has_columns:
                values["status"] = "ready"
                values["blocking_reason"] = None
                values["diagnostic"] = None
            else:
                values["blocking_reason"] = "metadata_access_unavailable"
                values["diagnostic"] = "The file was readable but did not contain usable tabular columns."
        except Exception as exc:
            values["probe_details"]["reachability"] = "failed"
            values["probe_details"]["read_only"] = "failed"
            values["probe_details"]["metadata"] = "failed"
            values["probe_details"]["timeout"] = "fallback"
            values["blocking_reason"] = "source_preflight_failed"
            values["diagnostic"] = _safe_diagnostic(exc)
            logger.warning(
                "KB_PREFLIGHT_FILE_FAILED connection_id=%s type=%s error_class=%s",
                connection.id,
                dialect,
                type(exc).__name__,
            )
        return await _persist_profile(
            db, connection_id=conn_id, expected_fingerprint=fingerprint, profile_values=values
        )

    if dialect not in {"mysql", "postgresql", "mongodb"}:
        values["blocking_reason"] = "unsupported_source_dialect"
        values["diagnostic"] = (
            "Stage 0 currently supports MySQL, PostgreSQL, and MongoDB sources."
        )
        logger.warning(
            "KB_PREFLIGHT_BLOCKED connection_id=%s reason=%s dialect=%s",
            connection.id,
            values["blocking_reason"],
            dialect,
        )
        return await _persist_profile(
            db, connection_id=conn_id, expected_fingerprint=fingerprint, profile_values=values
        )

    if not bool(getattr(connection, "is_read_only", False)):
        values["blocking_reason"] = "read_only_not_configured"
        values["diagnostic"] = "Enable read-only mode before verifying this connection."
        logger.warning(
            "KB_PREFLIGHT_BLOCKED connection_id=%s reason=%s",
            connection.id,
            values["blocking_reason"],
        )
        return await _persist_profile(
            db, connection_id=conn_id, expected_fingerprint=fingerprint, profile_values=values
        )

    try:
        owner = await db.get(User, connection.user_id)
        if owner is None:
            raise RuntimeError("connection owner is unavailable")
        if is_remote_query_proxy_connection(connection):
            probe_result, metadata = await _probe_proxy(db, connection, owner)
        else:
            # A warm pool may represent connection settings from before an edit.
            # Rebuild this mapping so the probe and metadata refresh measure the
            # exact configuration whose fingerprint will be persisted.
            await connection_pool.close_connection(connection.id)
            established = await asyncio.wait_for(
                connection_pool.establish_connection(
                    connection.id, _connection_details(connection)
                ),
                timeout=float(KB_PREFLIGHT_TIMEOUT_SECONDS),
            )
            if not established or connection.id not in connection_pool.pools:
                raise RuntimeError("connection pool unavailable")
            pool_info = connection_pool.pools[connection.id]
            probe_fn = (
                _probe_mongodb_pool
                if dialect == "mongodb"
                else _probe_relational_pool
            )
            probe_result = await asyncio.wait_for(
                asyncio.to_thread(probe_fn, connection, pool_info),
                timeout=float(KB_PREFLIGHT_TIMEOUT_SECONDS),
            )
            values["probe_details"]["reachability"] = "passed"
            values.update(probe_result)
            values["probe_details"]["read_only"] = (
                "passed" if values["read_only_verified"] else "failed"
            )
            metadata = await asyncio.wait_for(
                ensure_connection_table_metadata(
                    db,
                    user=owner,
                    connection=connection,
                    force_refresh=True,
                ),
                timeout=float(KB_PREFLIGHT_TIMEOUT_SECONDS),
            )

        values["probe_details"]["reachability"] = "passed"
        values.update(probe_result)
        tables = metadata.get("tables") or []
        if not tables:
            probe_result["metadata_access"]["tables"] = False
        elif dialect == "mongodb":
            probe_result["metadata_access"]["tables"] = True
            has_fields = any(
                isinstance(table, dict)
                and bool((table.get("schema_info") or {}).get("fields"))
                for table in tables
            )
            if has_fields:
                probe_result["metadata_access"]["columns"] = True
        values["probe_details"]["read_only"] = (
            "passed" if values["read_only_verified"] else "failed"
        )
        core_metadata_ready = all(
            values["metadata_access"][key]
            for key in _required_metadata_access_keys(connection)
        )
        values["probe_details"]["metadata"] = (
            "passed" if core_metadata_ready else "failed"
        )
        values["probe_details"]["timeout"] = (
            "passed" if values["supports_statement_timeout"] else "fallback"
        )
        values["timeout_strategy"] = (
            "connector_capability"
            if values["supports_statement_timeout"]
            else "application_timeout"
        )

        if not values["read_only_verified"]:
            values["blocking_reason"] = "read_only_not_verified"
        elif not core_metadata_ready:
            values["blocking_reason"] = "metadata_access_unavailable"
        else:
            values["status"] = "ready"
            values["blocking_reason"] = None
            values["connection_health"] = "ready"
            values["diagnostic"] = None
    except Exception as exc:
        try:
            await db.rollback()
        except Exception:
            pass
        if values["probe_details"]["reachability"] == "not_run":
            values["probe_details"]["reachability"] = "failed"
            values["blocking_reason"] = "source_preflight_failed"
        elif values["probe_details"]["read_only"] != "passed":
            values["probe_details"]["read_only"] = "failed"
            values["blocking_reason"] = "read_only_not_verified"
        else:
            values["probe_details"]["metadata"] = "failed"
            values["blocking_reason"] = "metadata_access_unavailable"
        values["diagnostic"] = _safe_diagnostic(exc)
        logger.warning(
            "KB_PREFLIGHT_PROBE_FAILED connection_id=%s reason=%s error_class=%s "
            "reachability=%s read_only=%s metadata=%s timeout=%s",
            conn_id,
            values["blocking_reason"],
            type(exc).__name__,
            values["probe_details"]["reachability"],
            values["probe_details"]["read_only"],
            values["probe_details"]["metadata"],
            values["probe_details"]["timeout"],
        )

    return await _persist_profile(
        db, connection_id=conn_id, expected_fingerprint=fingerprint, profile_values=values
    )


async def load_latest_profile(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
) -> tuple[KBConnectionCapabilityProfile, Stage0CapabilityProfile] | None:
    row = (
        await db.execute(
            select(KBConnectionCapabilityProfile)
            .where(
                KBConnectionCapabilityProfile.company_code == company_code,
                KBConnectionCapabilityProfile.connection_id == connection_id,
            )
            .order_by(
                KBConnectionCapabilityProfile.verified_at.desc(),
                KBConnectionCapabilityProfile.id.desc(),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    return row, Stage0CapabilityProfile.model_validate(
        safe_json_loads(row.profile_json, default=None)
    )


def _aware(value: Any):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


async def require_fresh_ready_profile(
    db: AsyncSession,
    *,
    company_code: str,
    connection: Connection,
) -> Stage0CapabilityProfile:
    try:
        loaded = await load_latest_profile(
            db, company_code=company_code, connection_id=connection.id
        )
    except Exception as exc:
        raise CapabilityProfileRequiredError("preflight_invalid") from exc
    if loaded is None:
        raise CapabilityProfileRequiredError("preflight_required")
    _, profile = loaded
    if profile.status != "ready":
        raise CapabilityProfileRequiredError(
            profile.blocking_reason or "preflight_blocking"
        )
    if _aware(profile.expires_at) <= utcnow():
        raise CapabilityProfileRequiredError("preflight_stale")
    if profile.connection_config_fingerprint != connection_config_fingerprint(connection):
        raise CapabilityProfileRequiredError("preflight_stale_connection_changed")
    if not profile.read_only_verified or profile.connection_health != "ready":
        raise CapabilityProfileRequiredError("preflight_blocking")
    if not all(
        getattr(profile.metadata_access, key)
        for key in _required_metadata_access_keys(connection)
    ):
        raise CapabilityProfileRequiredError("metadata_access_unavailable")
    return profile


def profile_response(profile: Stage0CapabilityProfile) -> dict[str, Any]:
    is_stale = _aware(profile.expires_at) <= utcnow()
    ready = profile.status == "ready" and not is_stale
    return {
        **profile.model_dump(mode="json"),
        "ready": ready,
        "is_stale": is_stale,
        "message": (
            "Connection verified and ready for knowledge-base runs."
            if ready
            else "Connection preflight is blocking; resolve the reason and verify again."
        ),
        "preflight_endpoint": f"/kb/connections/{profile.connection_id}/preflight",
    }
