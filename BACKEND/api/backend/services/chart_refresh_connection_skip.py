"""Durable connection-level circuit breaker for chart refresh.

Relational connection health fields are authoritative. Redis holds only a short-lived
open-circuit cache marker and a half-open probe lock.
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Optional

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import (
    CHART_REFRESH_AUTO_PAUSE_FAILURES,
    CHART_REFRESH_BACKOFF_SECONDS,
    CHART_REFRESH_PROBE_LOCK_SECONDS,
)
from core.connection_pool import connection_pool
from core.maven_db_guard import (
    MavenDBAccessRestrictedError,
    MAVEN_DB_OFF_HOURS_ERROR_CODE,
    get_maven_db_restricted_payload,
    is_maven_db_access_allowed,
    is_maven_db_connection,
    unwrap_maven_db_restriction,
)


logger = logging.getLogger(__name__)

_CONN_SKIP_KEY = "chart_refresh:conn_skip:{connection_id}"
_CONN_PROBE_LOCK_KEY = "chart_refresh:conn_probe:{connection_id}"


class ConnectionHealthStatus(str, Enum):
    UNKNOWN = "unknown"
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    AUTO_PAUSED = "auto_paused"
    MANUAL_PAUSED = "manual_paused"


class ErrorCategory(str, Enum):
    CONNECTION = "connection"
    CHART_QUERY = "chart_query"
    TRANSIENT_INFRA = "transient_infra"
    RESTRICTED = "restricted"
    UNKNOWN = "unknown"


class RefreshPauseReasonCode(str, Enum):
    AUTH_FAILED = "AUTH_FAILED"
    HOST_UNREACHABLE = "HOST_UNREACHABLE"
    NETWORK_TIMEOUT = "NETWORK_TIMEOUT"
    PROXY_UNAVAILABLE = "PROXY_UNAVAILABLE"
    CONNECTION_LOST = "CONNECTION_LOST"
    POOL_UNAVAILABLE = "POOL_UNAVAILABLE"
    MANUAL_PAUSE = "MANUAL_PAUSE"
    UNKNOWN_CONNECTION = "UNKNOWN_CONNECTION"
    MAVEN_DB_OFF_HOURS = "MAVEN_DB_OFF_HOURS"


class DispatchSkipReason(str, Enum):
    ALLOW = "allow"
    DEGRADED = "skipped_connection_degraded"
    PAUSED = "skipped_connection_paused"
    PROBE_IN_FLIGHT = "skipped_connection_probe_in_flight"


_SAFE_REASON_MESSAGES = {
    RefreshPauseReasonCode.AUTH_FAILED: "Credentials rejected",
    RefreshPauseReasonCode.HOST_UNREACHABLE: "Source unavailable",
    RefreshPauseReasonCode.NETWORK_TIMEOUT: "Source timed out",
    RefreshPauseReasonCode.PROXY_UNAVAILABLE: "Proxy unavailable",
    RefreshPauseReasonCode.CONNECTION_LOST: "Connection lost",
    RefreshPauseReasonCode.POOL_UNAVAILABLE: "Connection pool unavailable",
    RefreshPauseReasonCode.MANUAL_PAUSE: "Refresh paused by administrator",
    RefreshPauseReasonCode.UNKNOWN_CONNECTION: "Source unavailable",
    RefreshPauseReasonCode.MAVEN_DB_OFF_HOURS: get_maven_db_restricted_payload()["message"],
}

# Chart-specific SQL / query failures must never open the connection circuit.
_CHART_QUERY_PATTERNS = (
    re.compile(r"unknown column", re.I),
    re.compile(r"doesn't exist", re.I),
    re.compile(r"does not exist", re.I),
    re.compile(r"syntax error", re.I),
    re.compile(r"you have an error in your sql syntax", re.I),
    re.compile(r"invalid function", re.I),
    re.compile(r"permission denied for (table|relation|schema)", re.I),
    re.compile(r"access denied for table", re.I),
    re.compile(r"canceling statement due to statement timeout", re.I),
    re.compile(r"querycanceled", re.I),
    re.compile(r"deadlock found", re.I),
    re.compile(r"lock wait timeout", re.I),
    re.compile(r"duplicate column", re.I),
    re.compile(r"ambiguous column", re.I),
)

_TRANSIENT_INFRA_PATTERNS = (
    re.compile(r"rabbitmq", re.I),
    re.compile(r"amqp", re.I),
    re.compile(r"broker unavailable", re.I),
    re.compile(r"redis", re.I),
    re.compile(r"worker.*(terminat|shutdown|lost)", re.I),
    re.compile(r"soft.?time.?limit", re.I),
)

# Explicit connection-level codes / messages (no bare OperationalError).
_MYSQL_CONNECTION_CODES = {1045, 2002, 2003, 2006, 2013}
_PG_CONNECTION_SQLSTATES = {
    "28P01",  # invalid password
    "08001",  # unable to connect
    "08006",  # connection failure
    "57P01",  # admin shutdown
}

_CONNECTION_MESSAGE_PATTERNS = (
    (re.compile(r"access denied", re.I), RefreshPauseReasonCode.AUTH_FAILED),
    (re.compile(r"authentication failed", re.I), RefreshPauseReasonCode.AUTH_FAILED),
    (re.compile(r"password authentication failed", re.I), RefreshPauseReasonCode.AUTH_FAILED),
    (re.compile(r"can't connect", re.I), RefreshPauseReasonCode.HOST_UNREACHABLE),
    (re.compile(r"could not connect", re.I), RefreshPauseReasonCode.HOST_UNREACHABLE),
    (re.compile(r"connection refused", re.I), RefreshPauseReasonCode.HOST_UNREACHABLE),
    (re.compile(r"name or service not known", re.I), RefreshPauseReasonCode.HOST_UNREACHABLE),
    (re.compile(r"nodename nor servname provided", re.I), RefreshPauseReasonCode.HOST_UNREACHABLE),
    (re.compile(r"connection timed? ?out", re.I), RefreshPauseReasonCode.NETWORK_TIMEOUT),
    (re.compile(r"timed? ?out", re.I), RefreshPauseReasonCode.NETWORK_TIMEOUT),
    (re.compile(r"server has gone away", re.I), RefreshPauseReasonCode.CONNECTION_LOST),
    (re.compile(r"lost connection", re.I), RefreshPauseReasonCode.CONNECTION_LOST),
    (re.compile(r"connection pool unavailable", re.I), RefreshPauseReasonCode.POOL_UNAVAILABLE),
    (re.compile(r"proxy.*(unavailable|error|timeout|failed|returned)", re.I), RefreshPauseReasonCode.PROXY_UNAVAILABLE),
    (re.compile(r"proxy api", re.I), RefreshPauseReasonCode.PROXY_UNAVAILABLE),
    (re.compile(r"tres", re.I), RefreshPauseReasonCode.PROXY_UNAVAILABLE),
)

_MYSQL_CODE_RE = re.compile(r"\(\s*(\d{4})\s*,")
_PG_SQLSTATE_RE = re.compile(r"\b([0-9A-Z]{5})\b")
_CREDENTIAL_RE = re.compile(
    r"(password|pwd|passwd|user(name)?|host|ip)\s*[=:]\s*\S+",
    re.I,
)
_IPV4_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
_EMAILISH_USER_RE = re.compile(r"'[^']+@[^']+'")


@dataclass(frozen=True)
class ClassifiedError:
    category: ErrorCategory
    reason_code: Optional[RefreshPauseReasonCode]
    safe_message: str
    raw_preview: str


@dataclass(frozen=True)
class DispatchGateResult:
    allow: bool
    outcome: str
    health_status: Optional[str] = None
    reason_code: Optional[str] = None


def connection_refresh_skip_key(connection_id: int) -> str:
    return _CONN_SKIP_KEY.format(connection_id=connection_id)


def connection_probe_lock_key(connection_id: int) -> str:
    return _CONN_PROBE_LOCK_KEY.format(connection_id=connection_id)


def backoff_seconds_for_failure_count(failure_count: int) -> Optional[int]:
    """
    Seconds until next half-open probe for the given consecutive failure count.

    Failure 1 → first backoff, failure 2 → second backoff, failure >= auto-pause → None.
    """
    if failure_count <= 0:
        return None
    if failure_count >= CHART_REFRESH_AUTO_PAUSE_FAILURES:
        return None
    index = min(failure_count, len(CHART_REFRESH_BACKOFF_SECONDS)) - 1
    return max(1, int(CHART_REFRESH_BACKOFF_SECONDS[index]))


def skip_ttl_seconds(
    *,
    next_refresh_at: Optional[datetime] = None,
    refresh_frequency: Optional[str] = None,
    now: Optional[datetime] = None,
    failure_count: int = 1,
) -> Optional[int]:
    """
    Redis cache TTL for an open circuit.

    Prefer explicit backoff from failure_count. `next_refresh_at` /
    `refresh_frequency` are ignored for breaker policy (manual sources included).
    """
    del next_refresh_at, refresh_frequency, now  # breaker TTL is policy-based
    return backoff_seconds_for_failure_count(max(1, failure_count))


def sanitize_error_message(error: BaseException | str, *, max_len: int = 200) -> str:
    message = str(error)
    message = _CREDENTIAL_RE.sub(r"\1=[REDACTED]", message)
    message = _EMAILISH_USER_RE.sub("'[REDACTED]'", message)
    message = _IPV4_RE.sub("[REDACTED_IP]", message)
    message = re.sub(r"using password:\s*YES", "using password: [REDACTED]", message, flags=re.I)
    message = re.sub(r"\s+", " ", message).strip()
    if len(message) > max_len:
        return message[: max_len - 3] + "..."
    return message


def _extract_mysql_code(message: str) -> Optional[int]:
    match = _MYSQL_CODE_RE.search(message)
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _extract_pg_sqlstate(error: BaseException | str, message: str) -> Optional[str]:
    orig = getattr(error, "orig", None) if isinstance(error, BaseException) else None
    for candidate in (error, orig):
        if candidate is None or isinstance(candidate, str):
            continue
        sqlstate = getattr(candidate, "sqlstate", None) or getattr(candidate, "pgcode", None)
        if sqlstate:
            return str(sqlstate).upper()
    match = _PG_SQLSTATE_RE.search(message)
    if match and match.group(1).upper() in _PG_CONNECTION_SQLSTATES:
        return match.group(1).upper()
    return None


def _classify_maven_restriction(error: BaseException | str) -> ClassifiedError | None:
    restricted: MavenDBAccessRestrictedError | None = None
    if isinstance(error, MavenDBAccessRestrictedError):
        restricted = error
    elif isinstance(error, BaseException):
        restricted = unwrap_maven_db_restriction(error)

    if restricted is None:
        return None

    payload = get_maven_db_restricted_payload()
    return ClassifiedError(
        category=ErrorCategory.RESTRICTED,
        reason_code=RefreshPauseReasonCode.MAVEN_DB_OFF_HOURS,
        safe_message=payload["message"],
        raw_preview=payload["message"],
    )


def classify_refresh_error(error: BaseException | str) -> ClassifiedError:
    restricted = _classify_maven_restriction(error)
    if restricted is not None:
        return restricted

    message = str(error)
    safe = sanitize_error_message(error)

    if (
        type(error).__name__ == "TresProxyError"
        or "Proxy API" in message
        or "proxy unavailable" in message.lower()
    ):
        return ClassifiedError(
            category=ErrorCategory.CONNECTION,
            reason_code=RefreshPauseReasonCode.PROXY_UNAVAILABLE,
            safe_message=_SAFE_REASON_MESSAGES[RefreshPauseReasonCode.PROXY_UNAVAILABLE],
            raw_preview=safe,
        )

    if any(pattern.search(message) for pattern in _TRANSIENT_INFRA_PATTERNS):
        return ClassifiedError(
            category=ErrorCategory.TRANSIENT_INFRA,
            reason_code=None,
            safe_message="Transient infrastructure error",
            raw_preview=safe,
        )

    if any(pattern.search(message) for pattern in _CHART_QUERY_PATTERNS):
        return ClassifiedError(
            category=ErrorCategory.CHART_QUERY,
            reason_code=None,
            safe_message="Chart query failed",
            raw_preview=safe,
        )

    mysql_code = _extract_mysql_code(message)
    if mysql_code in _MYSQL_CONNECTION_CODES:
        if mysql_code == 1045:
            reason = RefreshPauseReasonCode.AUTH_FAILED
        elif mysql_code in {2002, 2003}:
            reason = RefreshPauseReasonCode.HOST_UNREACHABLE
        elif mysql_code in {2006, 2013}:
            reason = RefreshPauseReasonCode.CONNECTION_LOST
        else:
            reason = RefreshPauseReasonCode.UNKNOWN_CONNECTION
        return ClassifiedError(
            category=ErrorCategory.CONNECTION,
            reason_code=reason,
            safe_message=_SAFE_REASON_MESSAGES[reason],
            raw_preview=safe,
        )

    pg_state = _extract_pg_sqlstate(error, message)
    if pg_state in _PG_CONNECTION_SQLSTATES:
        if pg_state == "28P01":
            reason = RefreshPauseReasonCode.AUTH_FAILED
        elif pg_state in {"08001", "08006"}:
            reason = RefreshPauseReasonCode.HOST_UNREACHABLE
        else:
            reason = RefreshPauseReasonCode.CONNECTION_LOST
        return ClassifiedError(
            category=ErrorCategory.CONNECTION,
            reason_code=reason,
            safe_message=_SAFE_REASON_MESSAGES[reason],
            raw_preview=safe,
        )

    for pattern, reason in _CONNECTION_MESSAGE_PATTERNS:
        if pattern.search(message):
            return ClassifiedError(
                category=ErrorCategory.CONNECTION,
                reason_code=reason,
                safe_message=_SAFE_REASON_MESSAGES[reason],
                raw_preview=safe,
            )

    # Bare OperationalError / unclassified → unknown (do NOT open circuit).
    return ClassifiedError(
        category=ErrorCategory.UNKNOWN,
        reason_code=None,
        safe_message="Chart refresh failed",
        raw_preview=safe,
    )


def is_connection_level_refresh_error(error: BaseException | str) -> bool:
    return classify_refresh_error(error).category == ErrorCategory.CONNECTION


def is_refresh_restricted_error(error: BaseException | str) -> bool:
    return classify_refresh_error(error).category == ErrorCategory.RESTRICTED


def _safe_reason_for_code(code: Optional[str | RefreshPauseReasonCode]) -> str:
    if code is None:
        return _SAFE_REASON_MESSAGES[RefreshPauseReasonCode.UNKNOWN_CONNECTION]
    try:
        enum_code = (
            code
            if isinstance(code, RefreshPauseReasonCode)
            else RefreshPauseReasonCode(str(code))
        )
    except ValueError:
        return _SAFE_REASON_MESSAGES[RefreshPauseReasonCode.UNKNOWN_CONNECTION]
    return _SAFE_REASON_MESSAGES.get(
        enum_code,
        _SAFE_REASON_MESSAGES[RefreshPauseReasonCode.UNKNOWN_CONNECTION],
    )


async def _set_redis_skip_cache(
    redis_client,
    connection_id: int,
    *,
    reason_code: str,
    ttl_seconds: Optional[int],
) -> None:
    if redis_client is None or not ttl_seconds or ttl_seconds <= 0:
        return
    try:
        await redis_client.set(
            connection_refresh_skip_key(connection_id),
            reason_code,
            ex=int(ttl_seconds),
        )
    except Exception:
        logger.warning(
            "Could not cache connection refresh skip for connection_id=%s.",
            connection_id,
            exc_info=True,
        )


async def clear_connection_refresh_skip(redis_client, connection_id: int) -> None:
    if redis_client is None:
        return
    try:
        await redis_client.delete(connection_refresh_skip_key(connection_id))
    except Exception:
        logger.warning(
            "Could not clear connection refresh skip for connection_id=%s.",
            connection_id,
            exc_info=True,
        )


async def acquire_connection_probe_lock(redis_client, connection_id: int) -> bool:
    if redis_client is None:
        # Without Redis, allow a single inline probe path (scheduler still bounds concurrency).
        return True
    try:
        return bool(
            await redis_client.set(
                connection_probe_lock_key(connection_id),
                "1",
                nx=True,
                ex=CHART_REFRESH_PROBE_LOCK_SECONDS,
            )
        )
    except Exception:
        logger.warning(
            "Could not acquire probe lock for connection_id=%s; denying concurrent probe.",
            connection_id,
            exc_info=True,
        )
        return False


async def release_connection_probe_lock(redis_client, connection_id: int) -> None:
    if redis_client is None:
        return
    try:
        await redis_client.delete(connection_probe_lock_key(connection_id))
    except Exception:
        logger.warning(
            "Could not release probe lock for connection_id=%s.",
            connection_id,
            exc_info=True,
        )


def _status_value(connection: Any) -> str:
    raw = getattr(connection, "health_status", None) or ConnectionHealthStatus.UNKNOWN.value
    return str(raw)


async def evaluate_dispatch_gate(
    *,
    connection: Any,
    redis_client=None,
    now: Optional[datetime] = None,
    allow_half_open_probe: bool = False,
) -> DispatchGateResult:
    """Decide whether chart refresh dispatch may proceed for a connection."""
    current = now or datetime.now()
    status = _status_value(connection)

    if status == ConnectionHealthStatus.MANUAL_PAUSED.value:
        return DispatchGateResult(
            allow=False,
            outcome=DispatchSkipReason.PAUSED.value,
            health_status=status,
            reason_code=getattr(connection, "refresh_paused_reason_code", None),
        )

    if status == ConnectionHealthStatus.AUTO_PAUSED.value:
        return DispatchGateResult(
            allow=False,
            outcome=DispatchSkipReason.PAUSED.value,
            health_status=status,
            reason_code=getattr(connection, "refresh_paused_reason_code", None),
        )

    if status == ConnectionHealthStatus.DEGRADED.value:
        retry_at = getattr(connection, "next_refresh_retry_at", None)
        if retry_at is not None and current < retry_at:
            return DispatchGateResult(
                allow=False,
                outcome=DispatchSkipReason.DEGRADED.value,
                health_status=status,
                reason_code=getattr(connection, "refresh_paused_reason_code", None),
            )
        if allow_half_open_probe:
            acquired = await acquire_connection_probe_lock(
                redis_client,
                connection.id,
            )
            if not acquired:
                return DispatchGateResult(
                    allow=False,
                    outcome=DispatchSkipReason.PROBE_IN_FLIGHT.value,
                    health_status=status,
                    reason_code=getattr(connection, "refresh_paused_reason_code", None),
                )
            return DispatchGateResult(
                allow=True,
                outcome=DispatchSkipReason.ALLOW.value,
                health_status=status,
                reason_code=getattr(connection, "refresh_paused_reason_code", None),
            )
        return DispatchGateResult(
            allow=False,
            outcome=DispatchSkipReason.DEGRADED.value,
            health_status=status,
            reason_code=getattr(connection, "refresh_paused_reason_code", None),
        )

    # healthy / unknown — also honour Redis cache when present (fast path).
    if redis_client is not None:
        try:
            cached = await redis_client.get(connection_refresh_skip_key(connection.id))
            if cached:
                if status == ConnectionHealthStatus.HEALTHY.value:
                    await clear_connection_refresh_skip(redis_client, connection.id)
                else:
                    return DispatchGateResult(
                        allow=False,
                        outcome=DispatchSkipReason.DEGRADED.value,
                        health_status=status,
                        reason_code=(
                            cached.decode() if isinstance(cached, (bytes, bytearray)) else str(cached)
                        ),
                    )
        except Exception:
            logger.warning(
                "Redis skip-cache read failed for connection_id=%s; using durable state.",
                getattr(connection, "id", None),
                exc_info=True,
            )

    return DispatchGateResult(
        allow=True,
        outcome=DispatchSkipReason.ALLOW.value,
        health_status=status,
    )


async def is_connection_refresh_skipped(redis_client, connection_id: int) -> bool:
    """
    Fast skip check used by dispatcher/worker.

    Prefer Redis cache. On Redis miss/failure, load durable DB state and fail closed
    for paused/degraded-before-retry.
    """
    if redis_client is not None:
        try:
            if await redis_client.get(connection_refresh_skip_key(connection_id)):
                return True
        except Exception:
            logger.warning(
                "Could not read connection refresh skip for connection_id=%s; "
                "falling back to durable state.",
                connection_id,
                exc_info=True,
            )

    try:
        from config.database import db_manager
        from models import Connection

        async with db_manager.SessionLocal() as db:
            result = await db.execute(
                select(Connection).where(Connection.id == connection_id)
            )
            connection = result.scalar_one_or_none()
            if connection is None:
                return False
            gate = await evaluate_dispatch_gate(
                connection=connection,
                redis_client=None,
                allow_half_open_probe=False,
            )
            return not gate.allow
    except Exception:
        logger.warning(
            "Durable health lookup failed for connection_id=%s; fail-closed skip.",
            connection_id,
            exc_info=True,
        )
        # Fail closed: better to skip than storm a broken source when health is unknown.
        return True


async def load_connection_health(
    db: AsyncSession,
    connection_id: int,
) -> Any:
    from models import Connection

    result = await db.execute(
        select(Connection).where(
            Connection.id == connection_id,
            Connection.is_deleted == 0,
        )
    )
    return result.scalar_one_or_none()


async def resolve_chart_connection_ids(
    db: AsyncSession,
    chart_ids: list[int],
) -> dict[int, int]:
    if not chart_ids:
        return {}
    from models import Chart

    result = await db.execute(
        select(Chart.id, Chart.connection_id).where(Chart.id.in_(list(set(chart_ids))))
    )
    return {
        chart_id: connection_id
        for chart_id, connection_id in result.all()
        if connection_id is not None
    }


async def record_connection_refresh_success(
    db: AsyncSession,
    connection_id: int,
    *,
    redis_client=None,
    now: Optional[datetime] = None,
    enqueue_metakb_reconnect: bool = True,
) -> Any:
    from models import Connection

    current = now or datetime.now()
    result = await db.execute(
        select(Connection).where(Connection.id == connection_id).with_for_update()
    )
    connection = result.scalar_one_or_none()
    if connection is None:
        return None

    # Manual pause is sticky until explicit resume.
    if _status_value(connection) == ConnectionHealthStatus.MANUAL_PAUSED.value:
        connection.last_health_checked_at = current
        connection.last_health_success_at = current
        connection.isConnected = 1
        connection.health_version = int(connection.health_version or 0) + 1
        await db.commit()
        return connection

    previous_status = _status_value(connection)
    connection.health_status = ConnectionHealthStatus.HEALTHY.value
    connection.consecutive_refresh_failures = 0
    connection.next_refresh_retry_at = None
    connection.refresh_paused_reason_code = None
    connection.refresh_paused_reason_safe = None
    connection.refresh_auto_paused_at = None
    connection.last_health_checked_at = current
    connection.last_health_success_at = current
    connection.isConnected = 1
    connection.health_version = int(connection.health_version or 0) + 1
    if (
        enqueue_metakb_reconnect
        and previous_status != ConnectionHealthStatus.HEALTHY.value
    ):
        from metakb.constants import MetaKBEventType
        from metakb.lifecycle.events import enqueue_connection_reconnected
        from metakb.settings import METAKB_ENABLED
        from metakb.storage.outbox_repository import has_pending_outbox_event

        pending_create = False
        if METAKB_ENABLED and getattr(connection, "company_code", None):
            pending_create = await has_pending_outbox_event(
                db,
                company_code=str(connection.company_code),
                connection_id=int(connection.id),
                event_type=MetaKBEventType.CONNECTION_CREATED.value,
            )
        if not pending_create:
            await enqueue_connection_reconnected(db, connection)
    await db.commit()
    await clear_connection_refresh_skip(redis_client, connection_id)
    await release_connection_probe_lock(redis_client, connection_id)
    logger.info(
        "CHART_REFRESH_CONN_HEALTHY connection_id=%s health_version=%s",
        connection_id,
        connection.health_version,
    )
    return connection


async def record_connection_refresh_failure(
    db: AsyncSession,
    connection_id: int,
    error: BaseException | str,
    *,
    redis_client=None,
    now: Optional[datetime] = None,
) -> Any:
    classified = classify_refresh_error(error)
    if classified.category != ErrorCategory.CONNECTION:
        logger.info(
            "CHART_REFRESH_CONN_FAIL_IGNORED connection_id=%s category=%s preview=%s",
            connection_id,
            classified.category.value,
            classified.raw_preview,
        )
        return None

    from models import Connection

    current = now or datetime.now()
    result = await db.execute(
        select(Connection).where(Connection.id == connection_id).with_for_update()
    )
    connection = result.scalar_one_or_none()
    if connection is None:
        return None

    if _status_value(connection) == ConnectionHealthStatus.MANUAL_PAUSED.value:
        connection.last_health_checked_at = current
        connection.isConnected = 0
        connection.health_version = int(connection.health_version or 0) + 1
        await db.commit()
        return connection

    failures = int(connection.consecutive_refresh_failures or 0) + 1
    reason_code = classified.reason_code or RefreshPauseReasonCode.UNKNOWN_CONNECTION
    safe_message = classified.safe_message or _safe_reason_for_code(reason_code)

    connection.consecutive_refresh_failures = failures
    connection.refresh_paused_reason_code = reason_code.value
    connection.refresh_paused_reason_safe = safe_message
    connection.last_health_checked_at = current
    connection.isConnected = 0
    connection.health_version = int(connection.health_version or 0) + 1

    ttl: Optional[int] = None
    if failures >= CHART_REFRESH_AUTO_PAUSE_FAILURES:
        connection.health_status = ConnectionHealthStatus.AUTO_PAUSED.value
        connection.next_refresh_retry_at = None
        connection.refresh_auto_paused_at = current
        # Cache a long marker so dispatch stays quiet even if readers only check Redis.
        ttl = 24 * 60 * 60
        from metakb.lifecycle.events import enqueue_connection_paused

        await enqueue_connection_paused(db, connection)
    else:
        connection.health_status = ConnectionHealthStatus.DEGRADED.value
        ttl = backoff_seconds_for_failure_count(failures)
        connection.next_refresh_retry_at = current + timedelta(seconds=ttl or 300)

    await db.commit()
    await _set_redis_skip_cache(
        redis_client,
        connection_id,
        reason_code=reason_code.value,
        ttl_seconds=ttl,
    )
    await release_connection_probe_lock(redis_client, connection_id)
    logger.warning(
        "CHART_REFRESH_CONN_DEGRADED connection_id=%s failures=%s status=%s "
        "retry_at=%s reason_code=%s",
        connection_id,
        failures,
        connection.health_status,
        connection.next_refresh_retry_at,
        reason_code.value,
    )
    return connection


async def mark_connection_refresh_skipped(
    redis_client,
    connection_id: int,
    *,
    next_refresh_at: Optional[datetime] = None,
    refresh_frequency: Optional[str] = None,
    reason: str = "",
    db: Optional[AsyncSession] = None,
    failure_count: Optional[int] = None,
) -> int:
    """
    Compatibility wrapper: prefer durable record_connection_refresh_failure.

    When a DB session is provided, updates durable state. Otherwise sets Redis cache
    using policy backoff (works for manual sources too).
    """
    del next_refresh_at, refresh_frequency
    classified = classify_refresh_error(reason or "connection_error")
    if classified.category != ErrorCategory.CONNECTION and reason:
        # Force connection-level when caller explicitly marks skip (probe path).
        classified = ClassifiedError(
            category=ErrorCategory.CONNECTION,
            reason_code=RefreshPauseReasonCode.HOST_UNREACHABLE,
            safe_message=_SAFE_REASON_MESSAGES[RefreshPauseReasonCode.HOST_UNREACHABLE],
            raw_preview=sanitize_error_message(reason),
        )

    if db is not None:
        connection = await record_connection_refresh_failure(
            db,
            connection_id,
            reason or "connection_probe_failed",
            redis_client=redis_client,
        )
        if connection is None:
            return 0
        ttl = backoff_seconds_for_failure_count(
            int(connection.consecutive_refresh_failures or 1)
        )
        return int(ttl or 0)

    count = failure_count if failure_count is not None else 1
    ttl = backoff_seconds_for_failure_count(count) or (24 * 60 * 60)
    reason_code = (
        classified.reason_code.value
        if classified.reason_code
        else RefreshPauseReasonCode.HOST_UNREACHABLE.value
    )
    await _set_redis_skip_cache(
        redis_client,
        connection_id,
        reason_code=reason_code,
        ttl_seconds=ttl,
    )
    logger.warning(
        "CHART_REFRESH_CONN_SKIP connection_id=%s ttl_s=%s reason_code=%s",
        connection_id,
        ttl,
        reason_code,
    )
    return int(ttl)


async def pause_connection_refresh(
    db: AsyncSession,
    connection_id: int,
    *,
    redis_client=None,
    reason_safe: str = "Refresh paused by administrator",
    now: Optional[datetime] = None,
) -> Any:
    from models import Connection

    current = now or datetime.now()
    result = await db.execute(select(Connection).where(Connection.id == connection_id))
    connection = result.scalar_one_or_none()
    if connection is None:
        return None

    connection.health_status = ConnectionHealthStatus.MANUAL_PAUSED.value
    connection.isConnected = 0
    connection.refresh_paused_reason_code = RefreshPauseReasonCode.MANUAL_PAUSE.value
    connection.refresh_paused_reason_safe = sanitize_error_message(reason_safe, max_len=255)
    connection.refresh_manual_paused_at = current
    connection.next_refresh_retry_at = None
    connection.last_health_checked_at = current
    connection.health_version = int(connection.health_version or 0) + 1
    from metakb.lifecycle.events import enqueue_connection_paused

    await enqueue_connection_paused(db, connection)
    await db.commit()
    await _set_redis_skip_cache(
        redis_client,
        connection_id,
        reason_code=RefreshPauseReasonCode.MANUAL_PAUSE.value,
        ttl_seconds=24 * 60 * 60,
    )
    return connection


async def resume_connection_refresh(
    db: AsyncSession,
    connection_id: int,
    *,
    redis_client=None,
    require_healthy_probe: bool = True,
    now: Optional[datetime] = None,
) -> tuple[Any, bool, str]:
    """
    Clear manual/auto pause after an optional successful probe.

    Returns (connection, success, safe_message).
    """
    from models import Connection

    current = now or datetime.now()
    result = await db.execute(select(Connection).where(Connection.id == connection_id))
    connection = result.scalar_one_or_none()
    if connection is None:
        return None, False, "Connection not found"

    if require_healthy_probe:
        probe_ok, _probe_error = await probe_connection_for_refresh(connection)
        connection.last_health_checked_at = current
        if not probe_ok:
            connection.isConnected = 0
            connection.health_version = int(connection.health_version or 0) + 1
            await db.commit()
            return connection, False, "Health test failed; refresh not resumed"

    connection.health_status = ConnectionHealthStatus.HEALTHY.value
    connection.consecutive_refresh_failures = 0
    connection.next_refresh_retry_at = None
    connection.refresh_paused_reason_code = None
    connection.refresh_paused_reason_safe = None
    connection.refresh_auto_paused_at = None
    connection.refresh_manual_paused_at = None
    connection.last_health_success_at = current
    connection.isConnected = 1
    connection.health_version = int(connection.health_version or 0) + 1
    from metakb.lifecycle.events import enqueue_connection_reconnected

    await enqueue_connection_reconnected(db, connection)
    await db.commit()
    await clear_connection_refresh_skip(redis_client, connection_id)
    await release_connection_probe_lock(redis_client, connection_id)
    return connection, True, "Connection healthy; refresh resumed"


def health_allowed_actions(connection: Any, *, can_manage: bool) -> list[str]:
    actions = ["test"] if can_manage else []
    status = _status_value(connection)
    if not can_manage:
        return actions
    if status == ConnectionHealthStatus.MANUAL_PAUSED.value:
        actions.append("resume")
    elif status == ConnectionHealthStatus.AUTO_PAUSED.value:
        actions.append("resume")
    else:
        actions.append("pause")
        if status == ConnectionHealthStatus.DEGRADED.value:
            actions.append("resume")
    return actions


def connection_health_payload(connection: Any, *, can_manage: bool) -> dict[str, Any]:
    status = _status_value(connection)
    is_connected = int(getattr(connection, "isConnected", 0) or 0)
    if status in {
        ConnectionHealthStatus.AUTO_PAUSED.value,
        ConnectionHealthStatus.MANUAL_PAUSED.value,
        ConnectionHealthStatus.DEGRADED.value,
    }:
        is_connected = 0
    return {
        "connection_id": connection.id,
        "company_code": getattr(connection, "company_code", None),
        "health_status": status,
        "is_connected": bool(is_connected),
        "last_health_checked_at": getattr(connection, "last_health_checked_at", None),
        "last_health_success_at": getattr(connection, "last_health_success_at", None),
        "consecutive_refresh_failures": int(
            getattr(connection, "consecutive_refresh_failures", 0) or 0
        ),
        "next_refresh_retry_at": getattr(connection, "next_refresh_retry_at", None),
        "paused_reason_code": getattr(connection, "refresh_paused_reason_code", None),
        "paused_reason_safe": getattr(connection, "refresh_paused_reason_safe", None),
        "allowed_actions": health_allowed_actions(connection, can_manage=can_manage),
        "health_version": int(getattr(connection, "health_version", 0) or 0),
    }


async def probe_connection_for_refresh(
    connection: Any,
) -> tuple[bool, Optional[BaseException]]:
    """
    Lightweight connectivity check before fanout of sibling chart refreshes.

    Returns (ok, error). error is set when ok is False so callers can classify
    AUTH vs host/proxy failures instead of a generic probe string.
    """
    from services.tres_proxy import (
        is_remote_query_proxy_connection,
        probe_remote_proxy_connection,
    )

    proxy_backed = is_remote_query_proxy_connection(connection)
    temporary_pool_created = False
    try:
        if proxy_backed:
            await probe_remote_proxy_connection(connection)
            return True, None

        conn_details = {
            "type": connection.type,
            "host": connection.host,
            "port": connection.port,
            "database": connection.database,
            "username": connection.username,
            "encrypted_password": connection.encrypted_password,
            "schema_name": getattr(connection, "schema_name", None),
            "ssl_mode": getattr(connection, "ssl_mode", "prefer") or "prefer",
            "is_read_only": bool(
                1 if getattr(connection, "is_read_only", None) is None
                else getattr(connection, "is_read_only")
            ),
            "statement_timeout_ms": int(
                getattr(connection, "statement_timeout_ms", 30000) or 30000
            ),
        }

        if is_maven_db_connection(conn_details) and not is_maven_db_access_allowed():
            if connection.id in connection_pool.pools:
                try:
                    await connection_pool.establish_connection(connection.id, conn_details)
                except MavenDBAccessRestrictedError as exc:
                    return False, exc
            logger.info(
                "Maven DB refresh probe short-circuited connection_id=%s error_code=%s",
                getattr(connection, "id", None),
                MAVEN_DB_OFF_HOURS_ERROR_CODE,
            )
            return False, MavenDBAccessRestrictedError()

        if connection.id not in connection_pool.pools:
            established = await connection_pool.establish_connection(
                connection.id,
                conn_details,
            )
            if not established:
                return False, RuntimeError("connection pool unavailable")
            temporary_pool_created = connection.id in connection_pool.pools

        pool_info = connection_pool.pools.get(connection.id)
        if not pool_info:
            logger.warning(
                "Connection refresh probe has no local pool connection_id=%s type=%s; "
                "treating as unhealthy",
                getattr(connection, "id", None),
                getattr(connection, "type", None),
            )
            return False, RuntimeError("connection pool unavailable")

        conn_type = str(pool_info.get("type") or "").lower()

        def _ping() -> None:
            if conn_type == "mongodb":
                pool_info["pool"].admin.command("ping")
                return
            with pool_info["pool"].connect() as pool_conn:
                pool_conn.execute(text("SELECT 1"))

        await asyncio.to_thread(_ping)
        return True, None
    except MavenDBAccessRestrictedError as exc:
        return False, exc
    except Exception as exc:
        logger.warning(
            "Connection refresh probe failed connection_id=%s error=%s",
            getattr(connection, "id", None),
            sanitize_error_message(exc),
        )
        if not proxy_backed:
            try:
                await connection_pool.close_connection(connection.id)
            except Exception:
                pass
        return False, exc
    finally:
        if temporary_pool_created and connection.id in connection_pool.pools:
            try:
                await connection_pool.close_connection(connection.id)
            except Exception:
                logger.warning(
                    "Could not close temporary refresh probe pool connection_id=%s",
                    getattr(connection, "id", None),
                    exc_info=True,
                )
