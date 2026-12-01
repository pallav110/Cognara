"""Detect InnoDB lock contention on the platform (MySQL) database."""

from __future__ import annotations

import asyncio
import re

from sqlalchemy.ext.asyncio import AsyncSession

_MYSQL_LOCK_ERRNOS = frozenset({1205, 1213})
_LOCK_MESSAGE_PATTERNS = (
    re.compile(r"lock wait timeout", re.I),
    re.compile(r"deadlock found", re.I),
)


def _errno_from_exc(exc: BaseException) -> int | None:
    orig = getattr(exc, "orig", exc)
    errno = getattr(orig, "errno", None) or getattr(exc, "errno", None)
    if errno is None:
        args = getattr(orig, "args", None) or ()
        if args:
            try:
                errno = int(args[0])
            except (TypeError, ValueError):
                errno = None
    if errno is None:
        return None
    try:
        return int(errno)
    except (TypeError, ValueError):
        return None


def platform_db_errno(exc: BaseException) -> int | None:
    """Return MySQL errno from an exception chain when present."""
    visited: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        errno = _errno_from_exc(current)
        if errno is not None:
            return errno
        current = current.__cause__ or current.__context__
    return None


def is_platform_db_lock_contention(exc: BaseException) -> bool:
    """True for InnoDB lock wait timeout (1205) or deadlock (1213) on platform DB."""
    visited: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        errno = _errno_from_exc(current)
        if errno in _MYSQL_LOCK_ERRNOS:
            return True
        message = str(current)
        if any(pattern.search(message) for pattern in _LOCK_MESSAGE_PATTERNS):
            return True
        current = current.__cause__ or current.__context__
    return False


_LOCK_COMMIT_MAX_ATTEMPTS = 5
_LOCK_COMMIT_BASE_DELAY_SEC = 0.5
_LOCK_COMMIT_MAX_DELAY_SEC = 8.0


async def flush_session_with_lock_retry(db: AsyncSession) -> None:
    """Flush pending ORM work; retry briefly on InnoDB lock wait / deadlock."""
    last_exc: BaseException | None = None
    for attempt in range(_LOCK_COMMIT_MAX_ATTEMPTS):
        try:
            await db.flush()
            return
        except Exception as exc:
            last_exc = exc
            if not is_platform_db_lock_contention(exc):
                raise
            if attempt + 1 >= _LOCK_COMMIT_MAX_ATTEMPTS:
                raise
            delay = min(
                _LOCK_COMMIT_BASE_DELAY_SEC * (2**attempt),
                _LOCK_COMMIT_MAX_DELAY_SEC,
            )
            await asyncio.sleep(delay)
    if last_exc is not None:
        raise last_exc


async def commit_session_with_lock_retry(db: AsyncSession) -> None:
    """Commit the session; retry briefly on InnoDB lock wait / deadlock."""
    last_exc: BaseException | None = None
    for attempt in range(_LOCK_COMMIT_MAX_ATTEMPTS):
        try:
            await db.commit()
            return
        except Exception as exc:
            last_exc = exc
            if not is_platform_db_lock_contention(exc):
                await db.rollback()
                raise
            if attempt + 1 >= _LOCK_COMMIT_MAX_ATTEMPTS:
                await db.rollback()
                raise
            delay = min(
                _LOCK_COMMIT_BASE_DELAY_SEC * (2**attempt),
                _LOCK_COMMIT_MAX_DELAY_SEC,
            )
            await asyncio.sleep(delay)
    if last_exc is not None:
        await db.rollback()
        raise last_exc
