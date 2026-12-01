from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, Optional, Set

from sqlalchemy import delete, select

from config.database import db_manager
from models import Connection, ConnectionTablePreference, TableInfo, User
from services.cache import redis_manager
from services.connection_metadata_service import (
    _clear_connection_table_metadata_cache,
    replace_connection_table_metadata,
)
from services.runtime_settings import (
    get_tres_proxy_user_ids,
    get_tres_runtime_config,
    refresh_runtime_settings_cache,
)
from services.table_recommendation_service import (
    apply_connection_table_selection,
    refresh_connection_table_preferences,
)
from services.tres_proxy import (
    get_tres_proxy_connection_payload,
    infer_proxy_port_from_url,
    is_remote_query_proxy_connection,
    parse_mysql_schema_dump,
)
from utils.encryption import encrypt_password


logger = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parent.parent
DEFAULT_SCHEMA_FILE = APP_DIR / "sql" / "tresmaster.sql"
DEFAULT_CONNECTION_NAME = "tresmaster"


async def _load_user(db, user_id: int) -> User:
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None:
        raise RuntimeError(f"User {user_id} was not found.")
    return user


async def _resolve_existing_proxy_connection(
    db,
    *,
    user_id: int,
    connection_name: str,
) -> Optional[Connection]:
    result = await db.execute(
        select(Connection)
        .where(Connection.user_id == user_id)
        .order_by(Connection.id.desc())
    )
    connections = result.scalars().all()

    for connection in connections:
        if connection.connection_name == connection_name:
            if not is_remote_query_proxy_connection(connection):
                await _reset_existing_tres_connection_state(db, connection=connection)
            return connection

    for connection in connections:
        if not connection.is_deleted and is_remote_query_proxy_connection(connection):
            return connection
    return None


async def _reset_existing_tres_connection_state(
    db,
    *,
    connection: Connection,
) -> None:
    table_info_delete = await db.execute(
        delete(TableInfo).where(
            TableInfo.user_id == connection.user_id,
            TableInfo.connection_id == connection.id,
        )
    )
    preference_delete = await db.execute(
        delete(ConnectionTablePreference).where(
            ConnectionTablePreference.user_id == connection.user_id,
            ConnectionTablePreference.connection_id == connection.id,
        )
    )
    await db.commit()
    await _clear_connection_table_metadata_cache(
        user_id=connection.user_id,
        connection_id=connection.id,
    )
    logger.info(
        "[TRES_PROXY] reset existing same-name connection state "
        "connection_id=%s user_id=%s table_info_deleted=%s preferences_deleted=%s",
        connection.id,
        connection.user_id,
        table_info_delete.rowcount or 0,
        preference_delete.rowcount or 0,
    )


async def _upsert_proxy_connection(
    db,
    *,
    user: User,
    schema_sql: str,
    connection_name: str,
    database_name: Optional[str],
) -> tuple[Connection, int, str]:
    proxy_payload = get_tres_proxy_connection_payload(
        database_name=database_name,
        username=getattr(user, "username", None) or getattr(user, "email", None),
    )
    resolved_database, parsed_tables = parse_mysql_schema_dump(
        schema_sql,
        database_name=proxy_payload["database"],
    )

    existing_connection = await _resolve_existing_proxy_connection(
        db,
        user_id=user.id,
        connection_name=connection_name,
    )

    if existing_connection is None:
        connection = Connection(
            type="mysql",
            connection_name=connection_name,
            host=proxy_payload["host"],
            port=infer_proxy_port_from_url(proxy_payload["host"]),
            database=resolved_database,
            username=proxy_payload["username"],
            encrypted_password=encrypt_password(proxy_payload["password"]),
            user_id=user.id,
            company_code=user.company_id,
            isConnected=1,
        )
        db.add(connection)
        await db.commit()
        await db.refresh(connection)
        action = "created"
    else:
        connection = existing_connection
        connection.type = "mysql"
        connection.connection_name = connection_name
        connection.host = proxy_payload["host"]
        connection.port = infer_proxy_port_from_url(proxy_payload["host"])
        connection.database = resolved_database
        connection.username = proxy_payload["username"]
        connection.encrypted_password = encrypt_password(proxy_payload["password"])
        connection.company_code = connection.company_code or user.company_id
        connection.isConnected = 1
        connection.schema_name = None
        connection.refresh_frequency = "manual"
        connection.last_refreshed_at = None
        connection.next_refresh_at = None
        connection.is_deleted = 0
        await db.commit()
        await db.refresh(connection)
        action = "updated"

    await replace_connection_table_metadata(
        db,
        user_id=user.id,
        connection=connection,
        tables=parsed_tables,
        metadata_status=f"uploaded:{Path(connection_name).name}:script",
    )

    return connection, len(parsed_tables), action


async def bootstrap_tres_proxy_connection_for_user(
    *,
    user_id: int,
    schema_file: Path | str = DEFAULT_SCHEMA_FILE,
    connection_name: str = DEFAULT_CONNECTION_NAME,
    database_name: Optional[str] = None,
    skip_recommendations: bool = False,
    force_select_all: bool = False,
) -> Dict[str, Any]:
    schema_path = Path(schema_file).expanduser().resolve()
    if not schema_path.exists():
        raise RuntimeError(f"Schema file not found: {schema_path}")

    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()

    await refresh_runtime_settings_cache()
    runtime_config = get_tres_runtime_config()
    if not (runtime_config["api_url"] and runtime_config["bearer_token"]):
        raise RuntimeError(
            "Tres proxy is not configured. Set TRES Proxy runtime settings in superadmin "
            "and ensure TRES proxy user IDs are configured in superadmin runtime settings."
        )

    schema_sql = schema_path.read_text(encoding="utf-8")
    redis_was_connected = bool(redis_manager.redis_client)
    if not redis_was_connected:
        await redis_manager.connect()

    try:
        async with db_manager.SessionLocal() as db:
            user = await _load_user(db, user_id)
            tres_proxy_user_ids = get_tres_proxy_user_ids()
            if user.id not in tres_proxy_user_ids:
                logger.warning(
                    "[TRES_PROXY] user_id=%s is not in TRES_PROXY_USER_IDS=%s. "
                    "The seeded connection will be created, but no-connection_id "
                    "auto-resolution will not apply until the runtime setting is updated.",
                    user.id,
                    sorted(tres_proxy_user_ids),
                )

            connection, table_count, action = await _upsert_proxy_connection(
                db,
                user=user,
                schema_sql=schema_sql,
                connection_name=connection_name,
                database_name=database_name,
            )

            recommendation_count = None
            recommendations = None
            if not skip_recommendations or force_select_all:
                recommendations = await refresh_connection_table_preferences(
                    db,
                    user=user,
                    connection=connection,
                )
                recommendation_count = len(recommendations)

            if force_select_all:
                available_table_names = [
                    row["table_name"]
                    for row in (recommendations or [])
                    if row.get("is_available")
                ]
                recommendations = await apply_connection_table_selection(
                    db,
                    user=user,
                    connection=connection,
                    selected_tables=available_table_names,
                )
                recommendation_count = len(recommendations)

            summary = {
                "action": action,
                "user_id": user.id,
                "connection_id": connection.id,
                "connection_name": connection.connection_name,
                "database": connection.database,
                "table_count": table_count,
                "recommendation_count": recommendation_count,
                "schema_file": str(schema_path),
            }
            logger.info("[TRES_PROXY] bootstrap complete %s", summary)
            return summary
    finally:
        if not redis_was_connected:
            await redis_manager.close()


async def bootstrap_new_tres_proxy_users(
    *,
    previous_user_ids: Optional[Set[int]] = None,
    schema_file: Path | str = DEFAULT_SCHEMA_FILE,
    connection_name: str = DEFAULT_CONNECTION_NAME,
) -> Dict[str, Any]:
    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()

    await refresh_runtime_settings_cache()
    current_user_ids = get_tres_proxy_user_ids()
    previous_user_ids = set(previous_user_ids or set())
    new_user_ids = sorted(current_user_ids - previous_user_ids)

    results: Dict[str, Any] = {
        "previous_user_ids": sorted(previous_user_ids),
        "current_user_ids": sorted(current_user_ids),
        "new_user_ids": new_user_ids,
        "bootstrapped": [],
        "errors": [],
    }
    if not new_user_ids:
        logger.info("[TRES_PROXY] no new runtime user IDs to bootstrap")
        return results

    for user_id in new_user_ids:
        try:
            summary = await bootstrap_tres_proxy_connection_for_user(
                user_id=user_id,
                schema_file=schema_file,
                connection_name=connection_name,
            )
            results["bootstrapped"].append(summary)
        except Exception as exc:
            logger.exception(
                "[TRES_PROXY] auto-bootstrap failed for user_id=%s: %s",
                user_id,
                exc,
            )
            results["errors"].append(
                {
                    "user_id": user_id,
                    "error": str(exc),
                }
            )
    return results
