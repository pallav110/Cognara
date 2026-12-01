"""
Maven DB (mavenerp) off-hours access guard.

Centralizes window checks, connection identity classification, and the shared
restricted payload used by REST, SSE, and background jobs.
"""
from __future__ import annotations

import functools
import inspect
import json
import logging
from datetime import datetime, time
from typing import Any, AsyncIterator, Callable, Mapping, TypeVar
from zoneinfo import ZoneInfo

from sqlalchemy import event

from config import settings

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
MAVEN_DB_OFF_HOURS_ERROR_CODE = "MAVEN_DB_OFF_HOURS"
_installed_guard_engines: set[int] = set()

F = TypeVar("F", bound=Callable[..., Any])


class MavenDBAccessRestrictedError(Exception):
    """Raised when Maven DB access is blocked during the configured off-hours window."""

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or "Maven DB access is restricted during off-hours.")


def get_maven_db_restricted_payload() -> dict[str, str]:
    """Canonical restricted response payload — single source of truth."""
    cutoff = settings.MAVEN_DB_CUTOFF_TIME.strftime("%H:%M")
    resume = settings.MAVEN_DB_RESUME_TIME.strftime("%H:%M")
    return {
        "status": "restricted",
        "error_code": MAVEN_DB_OFF_HOURS_ERROR_CODE,
        "message": (
            f"Database access to the protected Maven source is disabled from "
            f"{cutoff} until {resume} Asia/Kolkata."
        ),
    }


def build_maven_db_restricted_job_result(**extra: Any) -> dict[str, Any]:
    """Background job / dispatch result carrying the canonical restricted payload."""
    return {**get_maven_db_restricted_payload(), **extra}


MAVEN_DB_RESTRICTED_PAYLOAD = get_maven_db_restricted_payload()


def format_maven_db_restricted_sse_event() -> str:
    """Single SSE event carrying the canonical restricted payload."""
    return f"data: {json.dumps(get_maven_db_restricted_payload())}\n\n"


async def iter_maven_db_restricted_sse_events() -> AsyncIterator[str]:
    """Yield one restricted SSE event and stop (dashboard / stream short-circuit)."""
    yield format_maven_db_restricted_sse_event()


def resolve_maven_db_restriction(exc: BaseException) -> MavenDBAccessRestrictedError | None:
    """Return a Maven restriction error when ``exc`` is or wraps one."""
    if isinstance(exc, MavenDBAccessRestrictedError):
        return exc
    return unwrap_maven_db_restriction(exc)


def _coerce_ist_datetime(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(IST)
    if now.tzinfo is None:
        raise ValueError(
            "Maven DB guard requires timezone-aware datetimes; pass an IST-aware `now`."
        )
    return now.astimezone(IST)


def _is_in_restricted_window(current: time, cutoff: time, resume: time) -> bool:
    """
    Cutoff inclusive, resume exclusive.

    Same-day window (cutoff < resume): restricted when cutoff <= current < resume.
    Cross-midnight window (cutoff > resume): restricted when current >= cutoff OR current < resume.
    """
    if cutoff < resume:
        return cutoff <= current < resume
    return current >= cutoff or current < resume


def is_maven_db_access_allowed(
    now: datetime | None = None,
    *,
    restriction_enabled: bool | None = None,
    cutoff: time | None = None,
    resume: time | None = None,
) -> bool:
    """Return True when Maven DB network access is permitted at `now` (defaults to current IST)."""
    enabled = (
        settings.MAVEN_DB_RESTRICTION_ENABLED
        if restriction_enabled is None
        else restriction_enabled
    )
    if not enabled:
        return True

    ist_now = _coerce_ist_datetime(now)
    effective_cutoff = cutoff if cutoff is not None else settings.MAVEN_DB_CUTOFF_TIME
    effective_resume = resume if resume is not None else settings.MAVEN_DB_RESUME_TIME
    return not _is_in_restricted_window(ist_now.time(), effective_cutoff, effective_resume)


def assert_maven_db_access_allowed(
    now: datetime | None = None,
    *,
    operation: str | None = None,
    connection_id: int | None = None,
) -> None:
    """Raise MavenDBAccessRestrictedError when Maven DB access is blocked."""
    if is_maven_db_access_allowed(now):
        return

    log_extra = {
        "operation": operation or "unknown",
        "connection_id": connection_id,
        "error_code": MAVEN_DB_OFF_HOURS_ERROR_CODE,
    }
    logger.info("maven_db_access_restricted", extra=log_extra)
    raise MavenDBAccessRestrictedError()


def _normalize_text(value: Any) -> str:
    return str(value or "").strip().lower()


def _normalize_port(value: Any) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def _extract_connection_fields(details_or_model: Any) -> Mapping[str, Any]:
    if hasattr(details_or_model, "type"):
        return {
            "type": getattr(details_or_model, "type", None),
            "host": getattr(details_or_model, "host", None),
            "port": getattr(details_or_model, "port", None),
            "database": getattr(details_or_model, "database", None),
            "username": getattr(details_or_model, "username", None),
        }

    if isinstance(details_or_model, Mapping):
        return {
            "type": details_or_model.get("type"),
            "host": details_or_model.get("host"),
            "port": details_or_model.get("port"),
            "database": details_or_model.get("database") or details_or_model.get("database_name"),
            "username": details_or_model.get("username") or details_or_model.get("user"),
        }

    raise TypeError("Expected a Connection model or connection-details mapping.")


def is_maven_db_connection(
    details_or_model: Any,
    *,
    host: str | None = None,
    port: int | None = None,
    database: str | None = None,
    username: str | None = None,
) -> bool:
    """
    Classify whether a connection targets the configured Maven MySQL source.

    Identity is matched on normalized (type, host, port, database). Username is
    deliberately excluded so credential rotation cannot bypass the source guard.
    Call before applying EXT_DB_HOST_OVERRIDE — use the source host from the caller.
    Unknown / incomplete objects are treated as non-Maven (return False).
    """
    try:
        fields = _extract_connection_fields(details_or_model)
    except TypeError:
        return False

    conn_type = _normalize_text(fields.get("type"))
    if conn_type != "mysql":
        return False

    conn_host = _normalize_text(host if host is not None else fields.get("host"))
    conn_port = port if port is not None else _normalize_port(fields.get("port"))
    conn_database = _normalize_text(database if database is not None else fields.get("database"))
    return (
        conn_host == _normalize_text(settings.MAVEN_DB_HOST)
        and conn_port == int(settings.MAVEN_DB_PORT)
        and conn_database == _normalize_text(settings.MAVEN_DB_NAME)
    )


def unwrap_maven_db_restriction(exc: BaseException | None) -> MavenDBAccessRestrictedError | None:
    """Recover MavenDBAccessRestrictedError when SQLAlchemy wraps listener failures."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, MavenDBAccessRestrictedError):
            return current
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None


def install_maven_db_sqlalchemy_guard(engine: Any) -> None:
    """Attach do_connect / execute listeners that enforce the Maven off-hours window."""
    engine_id = id(engine)
    if engine_id in _installed_guard_engines:
        return
    _installed_guard_engines.add(engine_id)

    @event.listens_for(engine, "do_connect")
    def _guard_do_connect(_dialect, _conn_rec, _cargs, _cparams) -> None:
        assert_maven_db_access_allowed(operation="sqlalchemy_do_connect")

    @event.listens_for(engine, "before_execute")
    def _guard_before_execute(_conn, _clauseelement, _multiparams, _params, _execution_options) -> None:
        assert_maven_db_access_allowed(operation="sqlalchemy_before_execute")

    @event.listens_for(engine, "before_cursor_execute")
    def _guard_before_cursor_execute(
        _conn, _cursor, _statement, _parameters, _context, _executemany
    ) -> None:
        assert_maven_db_access_allowed(operation="sqlalchemy_before_cursor_execute")


def _resolve_connection_details(
    fn: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    connection_arg: str,
) -> Any | None:
    if connection_arg in kwargs:
        return kwargs[connection_arg]

    signature = inspect.signature(fn)
    params = list(signature.parameters.keys())
    if connection_arg in params:
        index = params.index(connection_arg)
        if index < len(args):
            return args[index]
    return None


def restrict_maven_db_access(connection_arg: str = "connection_details") -> Callable[[F], F]:
    """Decorator for direct DB helpers — blocks Maven calls during off-hours."""

    def decorator(fn: F) -> F:
        if inspect.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                details = _resolve_connection_details(fn, args, kwargs, connection_arg)
                if details is not None and is_maven_db_connection(details):
                    assert_maven_db_access_allowed(operation=fn.__name__)
                return await fn(*args, **kwargs)

            return async_wrapper  # type: ignore[return-value]

        @functools.wraps(fn)
        def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
            details = _resolve_connection_details(fn, args, kwargs, connection_arg)
            if details is not None and is_maven_db_connection(details):
                assert_maven_db_access_allowed(operation=fn.__name__)
            return fn(*args, **kwargs)

        return sync_wrapper  # type: ignore[return-value]

    return decorator
