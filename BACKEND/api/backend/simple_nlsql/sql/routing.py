"""When to use catalog-direct SQL instead of the LangGraph paths."""

from __future__ import annotations

from typing import Any

from simple_nlsql.chat_routing import metakb_catalog_direct_allowed
from simple_nlsql.settings import SQL_CATALOG_DIRECT_ENABLED


_SQL_TYPES = frozenset({"mysql", "postgresql"})


def sql_catalog_direct_enabled_for_connection(db_type: str | None) -> bool:
    if not SQL_CATALOG_DIRECT_ENABLED:
        return False
    return str(db_type or "").strip().lower() in _SQL_TYPES


def should_route_sql_catalog_direct(
    *,
    db_type: str | None,
    catalog_pins: dict[str, Any] | None,
    catalog_snapshot: Any,
    nlsql_ready: bool = False,
) -> bool:
    if not sql_catalog_direct_enabled_for_connection(db_type):
        return False
    return metakb_catalog_direct_allowed(
        catalog_snapshot=catalog_snapshot,
        catalog_pins=catalog_pins,
        nlsql_ready=nlsql_ready,
    )
