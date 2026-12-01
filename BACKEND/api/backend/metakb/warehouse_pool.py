"""Warehouse pool helpers for MetaKB API and service callers."""

from __future__ import annotations

from typing import Any

from core.connection_pool import connection_pool
from metakb.errors import MetaKBError
from models import Connection


def _connection_details(connection: Connection) -> dict[str, Any]:
    raw_read_only = getattr(connection, "is_read_only", 1)
    raw_timeout = getattr(connection, "statement_timeout_ms", 30000)
    return {
        "type": connection.type,
        "host": connection.host,
        "port": connection.port,
        "database": connection.database,
        "username": connection.username,
        "encrypted_password": connection.encrypted_password,
        "schema_name": getattr(connection, "schema_name", None),
        "ssl_mode": getattr(connection, "ssl_mode", "prefer") or "prefer",
        "is_read_only": bool(raw_read_only if raw_read_only is not None else 1),
        "statement_timeout_ms": int(raw_timeout if raw_timeout is not None else 30000),
    }


async def ensure_warehouse_pool(connection: Connection) -> dict[str, Any]:
    """Establish or reuse the process-local warehouse pool for a connection."""
    connection_id = int(connection.id)
    if connection_id not in connection_pool.pools:
        established = await connection_pool.establish_connection(
            connection_id,
            _connection_details(connection),
        )
        if not established:
            raise MetaKBError(
                "Could not establish warehouse connection",
                code="warehouse_unavailable",
            )

    pool_info = connection_pool.pools.get(connection_id)
    if pool_info is None:
        raise MetaKBError(
            "Warehouse pool unavailable after establishment",
            code="warehouse_unavailable",
        )
    return pool_info
