"""MetaKB warehouse drivers."""

from __future__ import annotations

from metakb.constants import METAKB_SUPPORTED_ENGINES
from metakb.drivers.base import MetaKBDriver
from metakb.drivers.mongo.driver import MongoDriver
from metakb.drivers.mysql import MySQLDriver
from metakb.drivers.postgres import PostgresDriver
from metakb.errors import MetaKBUnsupportedConnectionError
from metakb.storage.identity import normalize_engine

_DRIVERS: dict[str, MetaKBDriver] = {
    "postgresql": PostgresDriver(),
    "mysql": MySQLDriver(),
    "mongodb": MongoDriver(),
}


def get_driver(engine: str) -> MetaKBDriver:
    normalized = normalize_engine(engine)
    if normalized not in METAKB_SUPPORTED_ENGINES:
        raise MetaKBUnsupportedConnectionError(f"Unsupported MetaKB engine: {engine}")
    driver = _DRIVERS.get(normalized)
    if driver is None:
        raise MetaKBUnsupportedConnectionError(f"No MetaKB driver registered for: {engine}")
    return driver


__all__ = ["MetaKBDriver", "get_driver", "MongoDriver", "MySQLDriver", "PostgresDriver"]
