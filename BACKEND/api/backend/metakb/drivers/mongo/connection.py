"""MongoDB warehouse connection helpers for MetaKB sync."""

from __future__ import annotations

from typing import Any

from pymongo import MongoClient
from pymongo.database import Database

from core.mongo_uri import build_mongo_connection_string


class MongoWarehouseHandle:
    """Handle passed to MetaKB MongoDriver methods (database-scoped)."""

    __slots__ = ("client", "database_name", "db")

    def __init__(self, client: MongoClient, database_name: str) -> None:
        self.client = client
        self.database_name = str(database_name or "").strip()
        self.db: Database = client[self.database_name]

    def close(self) -> None:
        """WarehouseCursorStream compatibility; shared client is not closed here."""
        return None

    def __enter__(self) -> MongoWarehouseHandle:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


class MongoWarehousePoolAdapter:
    """Adapts a shared MongoClient to the WarehouseCursorStream ``connect()`` API."""

    __slots__ = ("_client", "_database_name")

    def __init__(self, client: MongoClient, database_name: str) -> None:
        self._client = client
        self._database_name = str(database_name or "").strip()

    def connect(self) -> MongoWarehouseHandle:
        return MongoWarehouseHandle(self._client, self._database_name)


def build_mongo_client(
    *,
    host: str,
    port: int | None,
    database: str,
    username: str,
    password: str,
    auth_source: str = "admin",
) -> MongoClient:
    uri = build_mongo_connection_string(
        host=host,
        port=port,
        database=database,
        username=username,
        password=password,
        auth_source=auth_source,
    )
    return MongoClient(uri, serverSelectionTimeoutMS=15000)


def wrap_pool_for_metakb(pool: Any, database_name: str) -> MongoWarehousePoolAdapter:
    if isinstance(pool, MongoWarehousePoolAdapter):
        return pool
    if isinstance(pool, MongoClient):
        return MongoWarehousePoolAdapter(pool, database_name)
    raise TypeError(f"Expected MongoClient for MetaKB mongo sync, got {type(pool)!r}")
