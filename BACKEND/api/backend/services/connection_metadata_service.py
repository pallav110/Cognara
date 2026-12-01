from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import (
    CACHE_PREFIX_TABLE_METADATA,
    CACHE_PREFIX_TABLE_SCHEMA,
    CACHE_TTL_TABLE_METADATA,
    CACHE_TTL_TABLE_NAMES,
    CACHE_TTL_TABLE_SCHEMA,
    FILE_PARSE_REFRESH_STALE_MINUTES,
    FILE_PARSER_VERSION,
)
from core.connection_pool import connection_pool
from metakb.drivers.mongo.sampling import sample_collection_field_map
from models import Connection, TableInfo, User
from services.cache import redis_manager
from services.schema_cache import _schema_cache_key
from services.schema_cache import _table_names_cache_key
from services.tres_proxy import (
    fetch_remote_schema_metadata,
    is_remote_query_proxy_connection,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_file_connection(connection: Connection) -> bool:
    return str(getattr(connection, "type", "") or "").lower() in {"excel", "gsheet"}


def _is_file_parse_metadata_stale(*, file_asset: Any, parse_job: Any) -> bool:
    if file_asset is None or parse_job is None:
        return True

    parser_version = str(getattr(file_asset, "parser_version", "") or "").strip()
    if parser_version != FILE_PARSER_VERSION:
        return True

    parse_status = str(getattr(parse_job, "status", "") or "").lower()
    if parse_status not in {"succeeded", "needs_review"}:
        return True

    stale_minutes = max(int(FILE_PARSE_REFRESH_STALE_MINUTES or 0), 0)
    if stale_minutes <= 0:
        return False

    last_parsed_at = getattr(file_asset, "last_parsed_at", None) or getattr(parse_job, "finished_at", None)
    if last_parsed_at is None:
        return True

    if getattr(last_parsed_at, "tzinfo", None) is None:
        last_parsed_at = last_parsed_at.replace(tzinfo=timezone.utc)

    return last_parsed_at < (datetime.now(timezone.utc) - timedelta(minutes=stale_minutes))


def _table_metadata_cache_key(*, connection_id: int, user_id: int) -> str:
    return f"{CACHE_PREFIX_TABLE_METADATA}{user_id}:{connection_id}"


def _table_metadata_fingerprint_key(*, connection_id: int, user_id: int) -> str:
    return f"{CACHE_PREFIX_TABLE_METADATA}fingerprint:{user_id}:{connection_id}"


def _schema_cache_text(entry: Dict[str, Any]) -> str:
    table_name = entry.get("table_name") or "unknown_table"
    table_comment = entry.get("table_comment")
    schema_info = entry.get("schema_info") or {}
    columns = schema_info.get("columns") or []
    fields = schema_info.get("fields") or []

    lines: List[str] = [f"Table: {table_name}"]
    if table_comment:
        lines.append(f"Comment: {table_comment}")

    if columns:
        lines.append("Columns:")
        for column in columns:
            nullable = "NULL" if column.get("nullable") else "NOT NULL"
            default = column.get("default")
            default_text = f" DEFAULT {default}" if default is not None else ""
            comment = column.get("comment")
            comment_text = f" -- {comment}" if comment else ""
            lines.append(
                f"- {column.get('name')} {column.get('type')} {nullable}{default_text}{comment_text}"
            )
    elif fields:
        lines.append("Fields:")
        for field in fields:
            field_types = ", ".join(field.get("types") or [])
            lines.append(f"- {field.get('name')} ({field_types or 'unknown'})")

    return "\n".join(lines)


def _metadata_cache_ttl() -> int:
    try:
        ttl_value = int(CACHE_TTL_TABLE_METADATA)
        if ttl_value > 0:
            return ttl_value
    except (TypeError, ValueError):
        pass
    return int(CACHE_TTL_TABLE_SCHEMA)


def _table_metadata_fingerprint(tables: List[Dict[str, Any]]) -> str:
    normalized_tables = [
        {
            "database_name": entry.get("database_name"),
            "table_name": entry.get("table_name"),
            "schema_name": entry.get("schema_name"),
            "table_comment": entry.get("table_comment"),
            "schema_info": entry.get("schema_info"),
            "description": entry.get("description"),
        }
        for entry in tables
    ]
    payload = json.dumps(normalized_tables, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _table_schema_fingerprint(tables: List[Dict[str, Any]]) -> str:
    normalized_tables = [
        {
            "database_name": entry.get("database_name"),
            "table_name": entry.get("table_name"),
            "schema_name": entry.get("schema_name"),
            "table_comment": entry.get("table_comment"),
            "schema_info": entry.get("schema_info"),
        }
        for entry in tables
    ]
    payload = json.dumps(normalized_tables, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _serialize_table_info_row(row: TableInfo) -> Dict[str, Any]:
    try:
        parsed_schema_info = json.loads(row.schema_info or "{}")
    except json.JSONDecodeError:
        parsed_schema_info = {}

    if isinstance(parsed_schema_info, dict):
        schema_info = parsed_schema_info
    elif isinstance(parsed_schema_info, list):
        if all(isinstance(item, dict) for item in parsed_schema_info):
            schema_info = {
                "database_name": row.database_name,
                "schema_name": None,
                "table_name": row.table_name,
                "table_comment": None,
                "columns": parsed_schema_info,
                "source_type": "legacy_list_schema",
            }
        else:
            schema_info = {
                "database_name": row.database_name,
                "schema_name": None,
                "table_name": row.table_name,
                "table_comment": None,
                "raw_items": parsed_schema_info,
                "source_type": "legacy_list_schema",
            }
    else:
        schema_info = {}

    description = (row.description or "").strip()
    return {
        "id": row.id,
        "user_id": row.user_id,
        "connection_id": row.connection_id,
        "database_name": row.database_name,
        "table_name": row.table_name,
        "schema_name": schema_info.get("schema_name"),
        "table_comment": schema_info.get("table_comment"),
        "schema_info": schema_info,
        "description": description,
        "description_status": "ready" if description else "pending_agent",
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _group_fk_constraint_rows(rows: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """Group KEY_COLUMN_USAGE-style FK rows into per-table constraint dicts."""
    constraints: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for row in rows:
        left_table = str(row.get("left_table") or "").strip()
        right_table = str(row.get("right_table") or "").strip()
        left_column = str(row.get("left_column") or "").strip()
        right_column = str(row.get("right_column") or "").strip()
        if not (left_table and right_table and left_column and right_column):
            continue
        constraint_name = str(row.get("constraint_name") or "").strip() or None
        key = (left_table, constraint_name or f"{left_table}:{left_column}->{right_table}:{right_column}")
        entry = constraints.setdefault(
            key,
            {
                "constraint_name": constraint_name,
                "left_table": left_table,
                "left_columns": [],
                "right_table": right_table,
                "right_columns": [],
            },
        )
        if left_column not in entry["left_columns"]:
            entry["left_columns"].append(left_column)
        if right_column not in entry["right_columns"]:
            entry["right_columns"].append(right_column)

    by_table: Dict[str, List[Dict[str, Any]]] = {}
    for fk in constraints.values():
        # Agent 3A / parse_ddl shape aliases kept for nested schema_info consumers.
        if len(fk["left_columns"]) == 1 and len(fk["right_columns"]) == 1:
            fk["column"] = fk["left_columns"][0]
            fk["ref_table"] = fk["right_table"]
            fk["ref_column"] = fk["right_columns"][0]
        by_table.setdefault(fk["left_table"], []).append(fk)
    return by_table


def _attach_foreign_keys(
    tables: List[Dict[str, Any]],
    fks_by_table: Dict[str, List[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    for entry in tables:
        table_name = str(entry.get("table_name") or "")
        schema_info = entry.get("schema_info")
        if not isinstance(schema_info, dict):
            continue
        schema_info["foreign_keys"] = list(fks_by_table.get(table_name, []))
    return tables


def _normalize_sql_rows(
    *,
    connection: Connection,
    rows: List[Dict[str, Any]],
    db_type: str,
) -> List[Dict[str, Any]]:
    grouped: Dict[Tuple[str, str], Dict[str, Any]] = {}

    for row in rows:
        schema_name = row.get("schema_name")
        table_name = row.get("table_name")
        if not table_name:
            continue

        group_key = (str(schema_name or ""), str(table_name))
        entry = grouped.setdefault(
            group_key,
            {
                "database_name": getattr(connection, "database", None),
                "schema_name": schema_name,
                "table_name": table_name,
                "table_comment": row.get("table_comment"),
                "schema_info": {
                    "database_name": getattr(connection, "database", None),
                    "schema_name": schema_name,
                    "table_name": table_name,
                    "table_comment": row.get("table_comment"),
                    "columns": [],
                    "foreign_keys": [],
                    "source_type": db_type,
                    "extracted_at": _now_iso(),
                },
            },
        )

        entry["schema_info"]["columns"].append(
            {
                "name": row.get("column_name"),
                "type": row.get("data_type"),
                "nullable": str(row.get("is_nullable")).upper() == "YES",
                "default": row.get("column_default"),
                "comment": row.get("column_comment"),
                "is_primary": bool(row.get("is_primary")),
                "is_foreign": bool(row.get("is_foreign")),
            }
        )
        if row.get("is_primary") and row.get("column_name"):
            pks = entry["schema_info"].setdefault("primary_key", [])
            col_name = str(row.get("column_name"))
            if col_name not in pks:
                pks.append(col_name)

    return sorted(
        grouped.values(),
        key=lambda entry: (
            str(entry.get("schema_name") or ""),
            str(entry.get("table_name") or ""),
        ),
    )


async def _ensure_connection_pool(connection: Connection) -> None:
    if is_remote_query_proxy_connection(connection):
        return

    connection_details = {
        "type": connection.type,
        "host": connection.host,
        "port": connection.port,
        "database": connection.database,
        "username": connection.username,
        "encrypted_password": connection.encrypted_password,
    }
    # Always route through establish_connection so warm Maven pools re-check cutoff.
    await connection_pool.establish_connection(connection.id, connection_details)


async def _fetch_live_connection_metadata(connection: Connection) -> List[Dict[str, Any]]:
    if is_remote_query_proxy_connection(connection):
        return []
    await _ensure_connection_pool(connection)
    if connection.id not in connection_pool.pools:
        return []

    pool_info = connection_pool.pools[connection.id]
    db_type = (connection.type or "").lower()

    def fetch_sql_metadata() -> List[Dict[str, Any]]:
        with pool_info["pool"].connect() as pool_conn:
            if db_type == "postgresql":
                schema_name = getattr(connection, "schema_name", None)
                if schema_name:
                    query = text(
                        """
                        SELECT
                            cols.table_schema AS schema_name,
                            cols.table_name AS table_name,
                            cols.column_name AS column_name,
                            cols.data_type AS data_type,
                            cols.is_nullable AS is_nullable,
                            cols.column_default AS column_default,
                            pg_catalog.col_description(
                                (quote_ident(cols.table_schema) || '.' || quote_ident(cols.table_name))::regclass,
                                cols.ordinal_position
                            ) AS column_comment,
                            pg_catalog.obj_description(
                                (quote_ident(cols.table_schema) || '.' || quote_ident(cols.table_name))::regclass,
                                'pg_class'
                            ) AS table_comment,
                            EXISTS (
                                SELECT 1
                                FROM information_schema.table_constraints tc
                                JOIN information_schema.key_column_usage kcu
                                  ON tc.constraint_catalog = kcu.constraint_catalog
                                 AND tc.table_schema = kcu.table_schema
                                 AND tc.constraint_name = kcu.constraint_name
                                WHERE tc.constraint_type = 'PRIMARY KEY'
                                  AND tc.table_schema = cols.table_schema
                                  AND tc.table_name = cols.table_name
                                  AND kcu.column_name = cols.column_name
                            ) AS is_primary,
                            EXISTS (
                                SELECT 1
                                FROM information_schema.table_constraints tc
                                JOIN information_schema.key_column_usage kcu
                                  ON tc.constraint_catalog = kcu.constraint_catalog
                                 AND tc.table_schema = kcu.table_schema
                                 AND tc.constraint_name = kcu.constraint_name
                                WHERE tc.constraint_type = 'FOREIGN KEY'
                                  AND tc.table_schema = cols.table_schema
                                  AND tc.table_name = cols.table_name
                                  AND kcu.column_name = cols.column_name
                            ) AS is_foreign
                        FROM information_schema.columns cols
                        WHERE cols.table_schema = :schema_name
                        ORDER BY cols.table_schema, cols.table_name, cols.ordinal_position
                        """
                    )
                    rows = pool_conn.execute(query, {"schema_name": schema_name}).mappings().all()
                    fk_query = text(
                        """
                        SELECT
                            tc.constraint_name AS constraint_name,
                            kcu.table_name AS left_table,
                            kcu.column_name AS left_column,
                            ccu.table_name AS right_table,
                            ccu.column_name AS right_column
                        FROM information_schema.table_constraints AS tc
                        JOIN information_schema.key_column_usage AS kcu
                          ON tc.constraint_catalog = kcu.constraint_catalog
                         AND tc.table_schema = kcu.table_schema
                         AND tc.constraint_name = kcu.constraint_name
                        JOIN information_schema.referential_constraints AS rc
                          ON rc.constraint_catalog = tc.constraint_catalog
                         AND rc.constraint_schema = tc.constraint_schema
                         AND rc.constraint_name = tc.constraint_name
                        JOIN information_schema.key_column_usage AS ccu
                          ON ccu.constraint_catalog = rc.unique_constraint_catalog
                         AND ccu.constraint_schema = rc.unique_constraint_schema
                         AND ccu.constraint_name = rc.unique_constraint_name
                         AND ccu.ordinal_position = kcu.position_in_unique_constraint
                        WHERE tc.constraint_type = 'FOREIGN KEY'
                          AND tc.table_schema = :schema_name
                        ORDER BY tc.constraint_name, kcu.ordinal_position
                        """
                    )
                    fk_rows = pool_conn.execute(fk_query, {"schema_name": schema_name}).mappings().all()
                else:
                    query = text(
                        """
                        SELECT
                            cols.table_schema AS schema_name,
                            cols.table_name AS table_name,
                            cols.column_name AS column_name,
                            cols.data_type AS data_type,
                            cols.is_nullable AS is_nullable,
                            cols.column_default AS column_default,
                            pg_catalog.col_description(
                                (quote_ident(cols.table_schema) || '.' || quote_ident(cols.table_name))::regclass,
                                cols.ordinal_position
                            ) AS column_comment,
                            pg_catalog.obj_description(
                                (quote_ident(cols.table_schema) || '.' || quote_ident(cols.table_name))::regclass,
                                'pg_class'
                            ) AS table_comment,
                            EXISTS (
                                SELECT 1
                                FROM information_schema.table_constraints tc
                                JOIN information_schema.key_column_usage kcu
                                  ON tc.constraint_catalog = kcu.constraint_catalog
                                 AND tc.table_schema = kcu.table_schema
                                 AND tc.constraint_name = kcu.constraint_name
                                WHERE tc.constraint_type = 'PRIMARY KEY'
                                  AND tc.table_schema = cols.table_schema
                                  AND tc.table_name = cols.table_name
                                  AND kcu.column_name = cols.column_name
                            ) AS is_primary,
                            EXISTS (
                                SELECT 1
                                FROM information_schema.table_constraints tc
                                JOIN information_schema.key_column_usage kcu
                                  ON tc.constraint_catalog = kcu.constraint_catalog
                                 AND tc.table_schema = kcu.table_schema
                                 AND tc.constraint_name = kcu.constraint_name
                                WHERE tc.constraint_type = 'FOREIGN KEY'
                                  AND tc.table_schema = cols.table_schema
                                  AND tc.table_name = cols.table_name
                                  AND kcu.column_name = cols.column_name
                            ) AS is_foreign
                        FROM information_schema.columns cols
                        WHERE cols.table_schema NOT IN ('information_schema', 'pg_catalog')
                        ORDER BY cols.table_schema, cols.table_name, cols.ordinal_position
                        """
                    )
                    rows = pool_conn.execute(query).mappings().all()
                    fk_query = text(
                        """
                        SELECT
                            tc.constraint_name AS constraint_name,
                            kcu.table_name AS left_table,
                            kcu.column_name AS left_column,
                            ccu.table_name AS right_table,
                            ccu.column_name AS right_column
                        FROM information_schema.table_constraints AS tc
                        JOIN information_schema.key_column_usage AS kcu
                          ON tc.constraint_catalog = kcu.constraint_catalog
                         AND tc.table_schema = kcu.table_schema
                         AND tc.constraint_name = kcu.constraint_name
                        JOIN information_schema.referential_constraints AS rc
                          ON rc.constraint_catalog = tc.constraint_catalog
                         AND rc.constraint_schema = tc.constraint_schema
                         AND rc.constraint_name = tc.constraint_name
                        JOIN information_schema.key_column_usage AS ccu
                          ON ccu.constraint_catalog = rc.unique_constraint_catalog
                         AND ccu.constraint_schema = rc.unique_constraint_schema
                         AND ccu.constraint_name = rc.unique_constraint_name
                         AND ccu.ordinal_position = kcu.position_in_unique_constraint
                        WHERE tc.constraint_type = 'FOREIGN KEY'
                          AND tc.table_schema NOT IN ('information_schema', 'pg_catalog')
                        ORDER BY tc.constraint_name, kcu.ordinal_position
                        """
                    )
                    fk_rows = pool_conn.execute(fk_query).mappings().all()
                tables = _normalize_sql_rows(connection=connection, rows=list(rows), db_type=db_type)
                return _attach_foreign_keys(tables, _group_fk_constraint_rows(list(fk_rows)))

            if db_type == "mysql":
                query = text(
                    """
                    SELECT
                        cols.TABLE_SCHEMA AS schema_name,
                        cols.TABLE_NAME AS table_name,
                        cols.COLUMN_NAME AS column_name,
                        cols.DATA_TYPE AS data_type,
                        cols.IS_NULLABLE AS is_nullable,
                        cols.COLUMN_DEFAULT AS column_default,
                        NULLIF(cols.COLUMN_COMMENT, '') AS column_comment,
                        NULLIF(tbl.TABLE_COMMENT, '') AS table_comment,
                        (cols.COLUMN_KEY = 'PRI') AS is_primary,
                        (cols.COLUMN_KEY = 'MUL' AND EXISTS (
                            SELECT 1 FROM information_schema.KEY_COLUMN_USAGE kcu
                            WHERE kcu.TABLE_SCHEMA = cols.TABLE_SCHEMA
                              AND kcu.TABLE_NAME = cols.TABLE_NAME
                              AND kcu.COLUMN_NAME = cols.COLUMN_NAME
                              AND kcu.REFERENCED_TABLE_NAME IS NOT NULL
                        )) AS is_foreign
                    FROM information_schema.COLUMNS cols
                    LEFT JOIN information_schema.TABLES tbl
                        ON tbl.TABLE_SCHEMA = cols.TABLE_SCHEMA
                        AND tbl.TABLE_NAME = cols.TABLE_NAME
                    WHERE cols.TABLE_SCHEMA = :database_name
                    ORDER BY cols.TABLE_SCHEMA, cols.TABLE_NAME, cols.ORDINAL_POSITION
                    """
                )
                rows = pool_conn.execute(query, {"database_name": connection.database}).mappings().all()
                fk_query = text(
                    """
                    SELECT
                        kcu.CONSTRAINT_NAME AS constraint_name,
                        kcu.TABLE_NAME AS left_table,
                        kcu.COLUMN_NAME AS left_column,
                        kcu.REFERENCED_TABLE_NAME AS right_table,
                        kcu.REFERENCED_COLUMN_NAME AS right_column
                    FROM information_schema.KEY_COLUMN_USAGE kcu
                    WHERE kcu.TABLE_SCHEMA = :database_name
                      AND kcu.REFERENCED_TABLE_NAME IS NOT NULL
                    ORDER BY kcu.CONSTRAINT_NAME, kcu.ORDINAL_POSITION
                    """
                )
                fk_rows = pool_conn.execute(
                    fk_query, {"database_name": connection.database}
                ).mappings().all()
                tables = _normalize_sql_rows(connection=connection, rows=list(rows), db_type=db_type)
                return _attach_foreign_keys(tables, _group_fk_constraint_rows(list(fk_rows)))

        return []

    def fetch_mongo_metadata() -> List[Dict[str, Any]]:
        client = pool_info["pool"]
        db_instance = client[connection.database]
        from metakb.drivers.mongo.sampling import list_authorized_collection_names

        collection_names = list_authorized_collection_names(db_instance)
        payload: List[Dict[str, Any]] = []

        for collection_name in collection_names:
            collection = db_instance[collection_name]
            field_map = sample_collection_field_map(collection, per_side=5)
            fields = [
                {"name": field_name, "types": sorted(field_types)}
                for field_name, field_types in sorted(field_map.items(), key=lambda item: item[0])
            ]

            payload.append(
                {
                    "database_name": connection.database,
                    "schema_name": None,
                    "table_name": collection_name,
                    "table_comment": None,
                    "schema_info": {
                        "database_name": connection.database,
                        "schema_name": None,
                        "table_name": collection_name,
                        "table_comment": None,
                        "document_count": collection.estimated_document_count(),
                        "fields": fields,
                        "source_type": db_type,
                        "extracted_at": _now_iso(),
                    },
                }
            )

        return sorted(payload, key=lambda entry: str(entry.get("table_name") or ""))

    if db_type in {"postgresql", "mysql"}:
        return await asyncio.to_thread(fetch_sql_metadata)
    if db_type == "mongodb":
        return await asyncio.to_thread(fetch_mongo_metadata)
    return []


async def _fetch_connection_metadata_from_source(connection: Connection) -> tuple[List[Dict[str, Any]], str]:
    if is_remote_query_proxy_connection(connection):
        return await fetch_remote_schema_metadata(connection), "proxy_api"

    await _ensure_connection_pool(connection)
    if connection.id not in connection_pool.pools:
        raise RuntimeError("Connection pool is unavailable for schema refresh.")

    return await _fetch_live_connection_metadata(connection), "database"


async def _cache_connection_table_metadata(
    *,
    user_id: int,
    connection_id: int,
    tables: List[Dict[str, Any]],
) -> None:
    if not redis_manager.redis_client:
        return

    serialized_tables = json.dumps(tables, default=str)
    ttl_seconds = _metadata_cache_ttl()
    fingerprint = _table_metadata_fingerprint(tables)
    await redis_manager.redis_client.setex(
        _table_metadata_cache_key(connection_id=connection_id, user_id=user_id),
        ttl_seconds,
        serialized_tables,
    )
    await redis_manager.redis_client.setex(
        _table_metadata_fingerprint_key(connection_id=connection_id, user_id=user_id),
        ttl_seconds,
        fingerprint,
    )
    await redis_manager.redis_client.setex(
        _table_names_cache_key(connection_id, user_id),
        CACHE_TTL_TABLE_NAMES,
        json.dumps([table["table_name"] for table in tables]),
    )

    for table in tables:
        table_name = table.get("table_name")
        if not table_name:
            continue
        cache_key = _schema_cache_key(connection_id, [str(table_name)], user_id)
        await redis_manager.redis_client.setex(
            cache_key,
            CACHE_TTL_TABLE_SCHEMA,
            _schema_cache_text(table),
        )


async def _clear_connection_table_metadata_cache(
    *,
    user_id: int,
    connection_id: int,
) -> None:
    if not redis_manager.redis_client:
        return

    keys_to_delete = [
        _table_metadata_cache_key(connection_id=connection_id, user_id=user_id),
        _table_metadata_fingerprint_key(connection_id=connection_id, user_id=user_id),
        _table_names_cache_key(connection_id, user_id),
    ]

    async for key in redis_manager.redis_client.scan_iter(
        match=f"{CACHE_PREFIX_TABLE_SCHEMA}{user_id}:{connection_id}:*"
    ):
        keys_to_delete.append(key)

    if keys_to_delete:
        await redis_manager.redis_client.delete(*keys_to_delete)


async def _load_cached_table_metadata_fingerprint(
    *,
    user_id: int,
    connection_id: int,
) -> Optional[str]:
    if not redis_manager.redis_client:
        return None

    raw = await redis_manager.redis_client.get(
        _table_metadata_fingerprint_key(connection_id=connection_id, user_id=user_id)
    )
    if not raw:
        return None
    if isinstance(raw, bytes):
        return raw.decode("utf-8")
    return str(raw)


async def _count_cached_schema_keys(*, connection_id: int, user_id: int) -> int:
    if not redis_manager.redis_client:
        return 0

    count = 0
    async for _ in redis_manager.redis_client.scan_iter(
        match=f"{CACHE_PREFIX_TABLE_SCHEMA}{user_id}:{connection_id}:*"
    ):
        count += 1
    return count


async def _load_cached_connection_table_metadata(
    *,
    user_id: int,
    connection_id: int,
) -> Optional[List[Dict[str, Any]]]:
    if not redis_manager.redis_client:
        return None

    raw = await redis_manager.redis_client.get(
        _table_metadata_cache_key(connection_id=connection_id, user_id=user_id)
    )
    if not raw:
        return None

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None

    if not isinstance(parsed, list):
        return None
    return parsed


async def _load_persisted_connection_table_metadata(
    db: AsyncSession,
    *,
    user_id: int,
    connection_id: int,
) -> List[Dict[str, Any]]:
    result = await db.execute(
        select(TableInfo)
        .where(
            TableInfo.user_id == user_id,
            TableInfo.connection_id == connection_id,
        )
        .order_by(TableInfo.table_name.asc())
    )
    return [_serialize_table_info_row(row) for row in result.scalars().all()]


async def ensure_connection_table_metadata(
    db: AsyncSession,
    *,
    user: User,
    connection: Connection,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    user_id = user.id
    connection_id = connection.id

    if _is_file_connection(connection):
        file_asset = None
        latest_parse_job = None
        metadata_is_stale = False
        try:
            from services.file_ingestion.persistence import FileIngestionPersistence

            file_persistence = FileIngestionPersistence()
            file_asset = await file_persistence.get_file_asset(db, connection_id=connection_id)
            latest_parse_job = await file_persistence.get_latest_parse_job(db, connection_id=connection_id)
            metadata_is_stale = _is_file_parse_metadata_stale(
                file_asset=file_asset,
                parse_job=latest_parse_job,
            )
        except Exception:
            metadata_is_stale = False

        if not force_refresh:
            if not metadata_is_stale:
                cached = await _load_cached_connection_table_metadata(
                    user_id=user_id,
                    connection_id=connection_id,
                )
                if cached:
                    return {
                        "tables": cached,
                        "metadata_status": "ready",
                        "cache_status": "redis",
                    }

                persisted = await _load_persisted_connection_table_metadata(
                    db,
                    user_id=user_id,
                    connection_id=connection_id,
                )
                if persisted:
                    await _cache_connection_table_metadata(
                        user_id=user_id,
                        connection_id=connection_id,
                        tables=persisted,
                    )
                    return {
                        "tables": persisted,
                        "metadata_status": "ready",
                        "cache_status": "database",
                    }
            else:
                await _clear_connection_table_metadata_cache(
                    user_id=user_id,
                    connection_id=connection_id,
                )

        from services.file_ingestion.service import spreadsheet_refresh_coordinator

        refresh_result = await spreadsheet_refresh_coordinator.refresh_connection_schema(
            db,
            connection=connection,
            user=user,
            force_refresh=force_refresh or metadata_is_stale,
        )
        return {
            "tables": refresh_result.get("tables", []),
            "metadata_status": refresh_result.get("metadata_status", "ready"),
            "cache_status": refresh_result.get("cache_status", "database"),
        }

    if is_remote_query_proxy_connection(connection):
        if not force_refresh:
            cached = await _load_cached_connection_table_metadata(
                user_id=user_id,
                connection_id=connection_id,
            )
            if cached:
                return {
                    "tables": cached,
                    "metadata_status": "ready",
                    "cache_status": "redis",
                }

        persisted = await _load_persisted_connection_table_metadata(
            db,
            user_id=user_id,
            connection_id=connection_id,
        )
        if persisted:
            # For proxy-backed metadata, table_info rows are authoritative and
            # mostly stable. Avoid clearing/rebuilding cache on every request.
            # Rebuild only on explicit force_refresh or cold-cache path.
            if force_refresh:
                await _clear_connection_table_metadata_cache(
                    user_id=user_id,
                    connection_id=connection_id,
                )
            await _cache_connection_table_metadata(
                user_id=user_id,
                connection_id=connection_id,
                tables=persisted,
            )
            return {
                "tables": persisted,
                "metadata_status": "refreshed" if force_refresh else "ready",
                "cache_status": "database_authoritative",
            }

        await _clear_connection_table_metadata_cache(
            user_id=user_id,
            connection_id=connection_id,
        )
        return {
            "tables": [],
            "metadata_status": "pending_schema_upload",
            "cache_status": "database",
        }

    if not force_refresh:
        cached = await _load_cached_connection_table_metadata(
            user_id=user_id,
            connection_id=connection_id,
        )
        if cached:
            return {
                "tables": cached,
                "metadata_status": "ready",
                "cache_status": "redis",
            }

        persisted = await _load_persisted_connection_table_metadata(
            db,
            user_id=user_id,
            connection_id=connection_id,
        )
        if persisted:
            await _cache_connection_table_metadata(
                user_id=user_id,
                connection_id=connection_id,
                tables=persisted,
            )
            jev_snapshot = await _compile_jev_schema_snapshot_after_metadata(
                db,
                connection=connection,
                tables=persisted,
            )
            return {
                "tables": persisted,
                "metadata_status": "ready",
                "cache_status": "database",
                "jev_snapshot": jev_snapshot,
            }

    live_tables = await _fetch_live_connection_metadata(connection)
    return await replace_connection_table_metadata(
        db,
        user_id=user_id,
        connection=connection,
        tables=live_tables,
        metadata_status="refreshed" if force_refresh else "generated",
    )


async def replace_connection_table_metadata(
    db: AsyncSession,
    *,
    user_id: int,
    connection: Connection,
    tables: List[Dict[str, Any]],
    metadata_status: str = "uploaded",
) -> Dict[str, Any]:
    connection_id = connection.id
    existing_result = await db.execute(
        select(TableInfo).where(
            TableInfo.user_id == user_id,
            TableInfo.connection_id == connection_id,
        )
    )
    existing_rows = {row.table_name: row for row in existing_result.scalars().all()}
    table_names = {str(entry.get("table_name")) for entry in tables if entry.get("table_name")}

    for row in existing_rows.values():
        if row.table_name not in table_names:
            await db.delete(row)

    for entry in tables:
        table_name = str(entry.get("table_name") or "").strip()
        if not table_name:
            continue

        existing = existing_rows.get(table_name)
        serialized_schema_info = json.dumps(entry.get("schema_info") or {}, default=str)
        if existing:
            existing.database_name = entry.get("database_name") or connection.database
            existing.schema_info = serialized_schema_info
            existing.updated_at = datetime.now(timezone.utc)
            continue

        db.add(
            TableInfo(
                user_id=user_id,
                connection_id=connection_id,
                database_name=entry.get("database_name") or connection.database,
                table_name=table_name,
                schema_info=serialized_schema_info,
                description="",
            )
        )

    await db.commit()
    persisted = await _load_persisted_connection_table_metadata(
        db,
        user_id=user_id,
        connection_id=connection_id,
    )
    await _clear_connection_table_metadata_cache(
        user_id=user_id,
        connection_id=connection_id,
    )
    await _cache_connection_table_metadata(
        user_id=user_id,
        connection_id=connection_id,
        tables=persisted,
    )

    jev_snapshot = await _compile_jev_schema_snapshot_after_metadata(
        db,
        connection=connection,
        tables=persisted,
    )

    return {
        "tables": persisted,
        "metadata_status": metadata_status,
        "cache_status": "refreshed",
        "jev_snapshot": jev_snapshot,
    }


async def _compile_jev_schema_snapshot_after_metadata(
    db: AsyncSession,
    *,
    connection: Connection,
    tables: List[Dict[str, Any]],
) -> Dict[str, Any]:
    from jev_nlsql.onboarding import maybe_compile_jev_schema_snapshot

    return await maybe_compile_jev_schema_snapshot(
        db,
        connection=connection,
        tables=tables,
    )


async def sync_connection_table_metadata_for_user(
    *,
    db: AsyncSession,
    user: User,
    connection: Connection,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    return await ensure_connection_table_metadata(
        db,
        user=user,
        connection=connection,
        force_refresh=force_refresh,
    )


async def refresh_connection_table_metadata_from_source(
    db: AsyncSession,
    *,
    user: User,
    connection: Connection,
    refresh_recommendations: bool = True,
) -> Dict[str, Any]:
    from core.maven_db_guard import (
        MavenDBAccessRestrictedError,
        is_maven_db_access_allowed,
        is_maven_db_connection,
    )
    from services.table_recommendation_service import (
        get_connection_table_preferences,
        refresh_connection_table_preferences,
    )

    if (
        not _is_file_connection(connection)
        and is_maven_db_connection(connection)
        and not is_maven_db_access_allowed()
    ):
        raise MavenDBAccessRestrictedError()

    if _is_file_connection(connection):
        from services.file_ingestion.service import spreadsheet_refresh_coordinator

        refresh_result = await spreadsheet_refresh_coordinator.refresh_connection_schema(
            db,
            connection=connection,
            user=user,
            force_refresh=True,
        )

        recommendation_status = "ready"
        recommendations = await get_connection_table_preferences(
            db,
            user_id=user.id,
            connection_id=connection.id,
        )
        if refresh_recommendations and (
            refresh_result.get("schema_changed") or not recommendations
        ):
            try:
                recommendations, _ = await refresh_connection_table_preferences(
                    db,
                    user=user,
                    connection=connection,
                )
                recommendation_status = (
                    "refreshed" if refresh_result.get("schema_changed") else "generated"
                )
            except Exception:
                await db.rollback()
                recommendations = await get_connection_table_preferences(
                    db,
                    user_id=user.id,
                    connection_id=connection.id,
                )
                recommendation_status = "stale_after_refresh"

        jev_snapshot = refresh_result.get("jev_snapshot")
        if jev_snapshot is None:
            jev_snapshot = await _compile_jev_schema_snapshot_after_metadata(
                db,
                connection=connection,
                tables=refresh_result.get("tables", []),
            )

        return {
            "connection_id": connection.id,
            "user_id": user.id,
            "schema_source": refresh_result.get("schema_source", "file_parser"),
            "schema_changed": bool(refresh_result.get("schema_changed")),
            "tables": refresh_result.get("tables", []),
            "metadata_status": refresh_result.get("metadata_status", "ready"),
            "cache_status": refresh_result.get("cache_status", "database"),
            "recommendations": recommendations,
            "recommendation_status": recommendation_status,
            "warnings": refresh_result.get("warnings", []),
            "parse_confidence": refresh_result.get("parse_confidence"),
            "requires_review": refresh_result.get("requires_review"),
            "jev_snapshot": jev_snapshot,
        }

    persisted_before = await _load_persisted_connection_table_metadata(
        db,
        user_id=user.id,
        connection_id=connection.id,
    )
    before_fingerprint = _table_schema_fingerprint(persisted_before)

    source_tables, schema_source = await _fetch_connection_metadata_from_source(connection)
    after_fingerprint = _table_schema_fingerprint(source_tables)
    schema_changed = before_fingerprint != after_fingerprint

    if schema_changed or not persisted_before:
        metadata_bundle = await replace_connection_table_metadata(
            db,
            user_id=user.id,
            connection=connection,
            tables=source_tables,
            metadata_status=f"refreshed:{schema_source}",
        )
    else:
        metadata_bundle = {
            "tables": persisted_before,
            "metadata_status": "ready",
            "cache_status": "database",
        }
        await sync_connection_metadata_cache(
            db,
            connection=connection,
            user_id=user.id,
        )

    recommendation_status = "ready"
    recommendations = await get_connection_table_preferences(
        db,
        user_id=user.id,
        connection_id=connection.id,
    )
    if refresh_recommendations and (schema_changed or not recommendations):
        try:
            recommendations, _ = await refresh_connection_table_preferences(
                db,
                user=user,
                connection=connection,
            )
            recommendation_status = "refreshed" if schema_changed else "generated"
        except Exception:
            await db.rollback()
            recommendations = await get_connection_table_preferences(
                db,
                user_id=user.id,
                connection_id=connection.id,
            )
            recommendation_status = "stale_after_refresh"

    jev_snapshot = metadata_bundle.get("jev_snapshot")
    if not schema_changed and jev_snapshot is None:
        jev_snapshot = await _compile_jev_schema_snapshot_after_metadata(
            db,
            connection=connection,
            tables=metadata_bundle.get("tables", []),
        )

    return {
        "connection_id": connection.id,
        "user_id": user.id,
        "schema_source": schema_source,
        "schema_changed": schema_changed,
        "tables": metadata_bundle.get("tables", []),
        "metadata_status": metadata_bundle.get("metadata_status", "ready"),
        "cache_status": metadata_bundle.get("cache_status", "database"),
        "recommendations": recommendations,
        "recommendation_status": recommendation_status,
        "jev_snapshot": jev_snapshot,
    }


async def sync_connection_metadata_cache(
    db: AsyncSession,
    *,
    connection: Connection,
    user_id: Optional[int] = None,
) -> Dict[str, Any]:
    effective_user_id = user_id or connection.user_id
    connection_id = connection.id
    persisted = await _load_persisted_connection_table_metadata(
        db,
        user_id=effective_user_id,
        connection_id=connection_id,
    )

    if not persisted:
        await _clear_connection_table_metadata_cache(
            user_id=effective_user_id,
            connection_id=connection_id,
        )
        return {
            "connection_id": connection_id,
            "user_id": effective_user_id,
            "status": "cleared_no_tables",
            "table_count": 0,
        }

    current_fingerprint = _table_metadata_fingerprint(persisted)
    cached_fingerprint = await _load_cached_table_metadata_fingerprint(
        user_id=effective_user_id,
        connection_id=connection_id,
    )
    schema_key_count = await _count_cached_schema_keys(
        connection_id=connection_id,
        user_id=effective_user_id,
    )
    metadata_key_exists = False
    table_names_key_exists = False

    if redis_manager.redis_client:
        metadata_key_exists = bool(
            await redis_manager.redis_client.exists(
                _table_metadata_cache_key(connection_id=connection_id, user_id=effective_user_id)
            )
        )
        table_names_key_exists = bool(
            await redis_manager.redis_client.exists(
                _table_names_cache_key(connection_id, effective_user_id)
            )
        )

    cache_complete = (
        metadata_key_exists
        and table_names_key_exists
        and schema_key_count >= len(persisted)
    )

    if cache_complete and cached_fingerprint == current_fingerprint:
        return {
            "connection_id": connection_id,
            "user_id": effective_user_id,
            "status": "noop",
            "table_count": len(persisted),
            "fingerprint": current_fingerprint,
        }

    await _clear_connection_table_metadata_cache(
        user_id=effective_user_id,
        connection_id=connection_id,
    )
    await _cache_connection_table_metadata(
        user_id=effective_user_id,
        connection_id=connection_id,
        tables=persisted,
    )
    return {
        "connection_id": connection_id,
        "user_id": effective_user_id,
        "status": "refreshed",
        "table_count": len(persisted),
        "fingerprint": current_fingerprint,
        "previous_fingerprint": cached_fingerprint,
    }


async def sync_proxy_connection_metadata_cache(
    db: AsyncSession,
    *,
    connection: Connection,
    user_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Backward-compatible wrapper kept for older call sites.
    """
    return await sync_connection_metadata_cache(
        db,
        connection=connection,
        user_id=user_id,
    )
