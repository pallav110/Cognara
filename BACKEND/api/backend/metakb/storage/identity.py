"""MetaKB identity helpers: visibility fingerprint and connection gates."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any, Mapping

from sqlalchemy import or_

from metakb.constants import METAKB_SUPPORTED_ENGINES
from services.chart_refresh_connection_skip import ConnectionHealthStatus


def normalize_engine(connection_type: str | None) -> str:
    return str(connection_type or "").strip().lower()


def is_metakb_supported_engine(connection_type: str | None) -> bool:
    return normalize_engine(connection_type) in METAKB_SUPPORTED_ENGINES


def _is_metakb_supported_source(connection: Any) -> bool:
    if connection is None:
        return False
    if not is_metakb_supported_engine(getattr(connection, "type", None)):
        return False
    from services.tres_proxy import is_remote_query_proxy_connection

    if is_remote_query_proxy_connection(connection):
        return False
    return True


def is_metakb_eligible_for_lifecycle(
    connection: Any,
    event_type: str,
) -> bool:
    """Return True when a lifecycle outbox row should be written."""
    if not _is_metakb_supported_source(connection):
        return False
    if event_type == "metakb.connection_deleted":
        return True
    return int(getattr(connection, "is_deleted", 0) or 0) != 1


def is_metakb_supported_connection(connection: Any) -> bool:
    """Return True when MetaKB ingestion should run for an active connection."""
    if not _is_metakb_supported_source(connection):
        return False
    return int(getattr(connection, "is_deleted", 0) or 0) != 1


def is_metakb_auto_sync_allowed(
    connection: Any,
    *,
    now: datetime | None = None,
) -> bool:
    """Return True when scheduled MetaKB work may claim this connection."""
    if not is_metakb_supported_connection(connection):
        return False

    status = str(getattr(connection, "health_status", "") or "").strip().lower()
    if status in {
        ConnectionHealthStatus.MANUAL_PAUSED.value,
        ConnectionHealthStatus.AUTO_PAUSED.value,
    }:
        return False

    if status == ConnectionHealthStatus.DEGRADED.value:
        retry_at = getattr(connection, "next_refresh_retry_at", None)
        if retry_at is not None and now is not None and now < retry_at:
            return False
    return True


def visibility_scope_payload(connection: Any) -> dict[str, Any]:
    return {
        "engine": normalize_engine(getattr(connection, "type", None)),
        "host": str(getattr(connection, "host", "") or ""),
        "port": int(getattr(connection, "port", 0) or 0),
        "database": str(getattr(connection, "database", "") or ""),
        "username": str(getattr(connection, "username", "") or ""),
        "schema_name": str(getattr(connection, "schema_name", "") or ""),
        "ssl_mode": str(getattr(connection, "ssl_mode", "prefer") or "prefer"),
        "visibility": str(getattr(connection, "visibility", "personal") or "personal"),
    }


def compute_visibility_fingerprint(connection: Any) -> str:
    payload = visibility_scope_payload(connection)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def connection_snapshot(connection: Any) -> dict[str, Any]:
    return {
        **visibility_scope_payload(connection),
        "health_version": int(getattr(connection, "health_version", 0) or 0),
        "health_status": str(getattr(connection, "health_status", "") or ""),
        "company_code": getattr(connection, "company_code", None),
    }


def visibility_scope_changed(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    keys = ("engine", "host", "port", "database", "username", "schema_name", "ssl_mode", "visibility")
    return any(before.get(key) != after.get(key) for key in keys)


def auto_sync_connection_sql_conditions(connection_model: Any, *, now: datetime) -> list[Any]:
    """SQLAlchemy filters for connections eligible for scheduled MetaKB work."""
    paused_statuses = (
        ConnectionHealthStatus.MANUAL_PAUSED.value,
        ConnectionHealthStatus.AUTO_PAUSED.value,
    )
    return [
        connection_model.type.in_(tuple(METAKB_SUPPORTED_ENGINES)),
        or_(
            connection_model.health_status.is_(None),
            connection_model.health_status == "",
            connection_model.health_status.notin_(paused_statuses),
        ),
        or_(
            connection_model.health_status != ConnectionHealthStatus.DEGRADED.value,
            connection_model.next_refresh_retry_at.is_(None),
            connection_model.next_refresh_retry_at <= now,
        ),
    ]


def build_idempotency_key(
    *,
    company_code: str,
    connection_id: int,
    event_type: str,
    mutation_token: str,
) -> str:
    raw = f"{company_code}:{connection_id}:{event_type}:{mutation_token}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
