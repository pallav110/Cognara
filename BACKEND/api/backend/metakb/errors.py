"""MetaKB error types and safe error helpers."""

from __future__ import annotations

import asyncio
import re
from typing import Any


class MetaKBError(Exception):
    """Base MetaKB error."""

    code: str = "metakb_error"

    def __init__(self, message: str, *, code: str | None = None):
        super().__init__(message)
        if code is not None:
            self.code = code


class MetaKBUnsupportedConnectionError(MetaKBError):
    code = "unsupported_connection"


class MetaKBConnectionNotFoundError(MetaKBError):
    code = "connection_not_found"


class MetaKBLockError(MetaKBError):
    code = "lock_error"


class MetaKBLockContentionError(MetaKBLockError):
    code = "lock_contention"


class MetaKBLockUnavailableError(MetaKBLockError):
    code = "lock_unavailable"


class MetaKBProbeError(MetaKBError):
    code = "probe_failed"


class MetaKBFieldValuesNotEligibleError(MetaKBError):
    code = "field_values_not_eligible"


class MetaKBSyncCancelledError(MetaKBError):
    code = "sync_cancelled"


class MetaKBSyncFenceLostError(MetaKBLockContentionError):
    """Raised when the Redis sync-owner lease can no longer be renewed."""

    code = "sync_fence_lost"


_WAREHOUSE_TIMEOUT_MESSAGE_PATTERNS = (
    re.compile(r"canceling statement due to statement timeout", re.I),
    re.compile(r"statement timeout", re.I),
    re.compile(r"querycanceled", re.I),
    re.compile(r"max_statement_time", re.I),
    re.compile(r"maximum statement execution time", re.I),
    re.compile(r"query execution was interrupted", re.I),
    re.compile(r"execution time exceeded", re.I),
)

_WAREHOUSE_TIMEOUT_PG_CODES = frozenset({"57014"})
_WAREHOUSE_TIMEOUT_MYSQL_CODES = frozenset({1317, 1969, 3024})

_WAREHOUSE_PERMISSION_PG_CODES = frozenset({"42501"})
_WAREHOUSE_PERMISSION_MYSQL_CODES = frozenset({1044, 1045, 1142, 1370, 1698})

_WAREHOUSE_PERMISSION_MESSAGE_PATTERNS = (
    re.compile(r"permission denied", re.I),
    re.compile(r"access denied", re.I),
    re.compile(r"insufficient privilege", re.I),
    re.compile(r"not authorized", re.I),
    re.compile(r"command denied", re.I),
)


def _db_error_codes(exc: Any) -> tuple[str | None, int | None]:
    orig = getattr(exc, "orig", exc)
    pgcode = getattr(orig, "pgcode", None) or getattr(exc, "pgcode", None)
    errno = getattr(orig, "errno", None) or getattr(exc, "errno", None)
    if errno is not None:
        try:
            errno = int(errno)
        except (TypeError, ValueError):
            errno = None
    return (
        str(pgcode).strip() if pgcode else None,
        errno,
    )


def is_warehouse_permission_error(exc: BaseException) -> bool:
    """Return True when a warehouse exception indicates insufficient privileges."""
    visited: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in visited:
        visited.add(id(current))

        pgcode, errno = _db_error_codes(current)
        if pgcode in _WAREHOUSE_PERMISSION_PG_CODES:
            return True
        if errno in _WAREHOUSE_PERMISSION_MYSQL_CODES:
            return True

        message = str(current)
        if any(pattern.search(message) for pattern in _WAREHOUSE_PERMISSION_MESSAGE_PATTERNS):
            return True

        cause = current.__cause__
        context = current.__context__
        current = cause if cause is not None else context
    return False


def classify_warehouse_error(exc: BaseException) -> str | None:
    """Classify a warehouse error as ``permission`` or ``timeout`` when recognized."""
    if is_warehouse_permission_error(exc):
        return "permission"
    if is_warehouse_timeout_error(exc):
        return "timeout"
    return None


def is_warehouse_timeout_error(exc: BaseException) -> bool:
    """Return True when a warehouse exception indicates a statement timeout."""
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return True

    visited: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        if isinstance(current, (TimeoutError, asyncio.TimeoutError)):
            return True

        pgcode, errno = _db_error_codes(current)
        if pgcode in _WAREHOUSE_TIMEOUT_PG_CODES:
            return True
        if errno in _WAREHOUSE_TIMEOUT_MYSQL_CODES:
            return True

        message = str(current)
        if any(pattern.search(message) for pattern in _WAREHOUSE_TIMEOUT_MESSAGE_PATTERNS):
            return True

        cause = current.__cause__
        context = current.__context__
        current = cause if cause is not None else context
    return False


_MYSQL_LOCK_CONTENTION_ERRNOS = frozenset({1205, 1213})
_PG_LOCK_CONTENTION_CODES = frozenset({"55P03", "40P01"})


def is_db_lock_contention(exc: BaseException) -> bool:
    """Return True for InnoDB lock wait timeout, deadlock, and PG lock errors."""
    current: BaseException | None = exc
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        orig = getattr(current, "orig", current)
        errno = getattr(orig, "errno", None)
        if errno is not None:
            try:
                if int(errno) in _MYSQL_LOCK_CONTENTION_ERRNOS:
                    return True
            except (TypeError, ValueError):
                pass
        pgcode = getattr(orig, "pgcode", None) or getattr(current, "pgcode", None)
        if pgcode in _PG_LOCK_CONTENTION_CODES:
            return True
        message = str(current).lower()
        if "lock wait timeout" in message or "deadlock" in message:
            return True
        current = current.__cause__ or current.__context__
    return False


def sanitize_error_message(message: str, *, max_len: int = 512) -> str:
    text = " ".join(str(message or "").split())
    if len(text) <= max_len:
        return text
    return text[: max_len - 3] + "..."
