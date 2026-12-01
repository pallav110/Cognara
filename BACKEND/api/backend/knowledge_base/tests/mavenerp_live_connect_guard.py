"""Guard for opt-in live Maven test harnesses — blocks raw pymysql.connect during off-hours."""
from __future__ import annotations

from typing import Any, Mapping

from core.maven_db_guard import assert_maven_db_access_allowed, is_maven_db_connection


def assert_mavenerp_live_connect_allowed(
    config: Mapping[str, Any],
    *,
    operation: str = "mavenerp_live_test_connect",
) -> None:
    """Raise MavenDBAccessRestrictedError when live test config targets Maven during off-hours."""
    details = {
        "type": "mysql",
        "host": config.get("host"),
        "port": config.get("port"),
        "database": config.get("database"),
        "username": config.get("user") or config.get("username"),
    }
    if is_maven_db_connection(details):
        assert_maven_db_access_allowed(operation=operation)
