"""Short-lived app-DB advisory locks for MetaKB catalog registration."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import db_manager
from metakb.errors import MetaKBLockContentionError

logger = logging.getLogger(__name__)


def _catalog_lock_key(company_code: str, connection_id: int) -> str:
    return f"metakb:catalog:{company_code}:{int(connection_id)}"[:64]


def _session_dialect_name(db: AsyncSession) -> str:
    get_bind = getattr(db, "get_bind", None)
    if get_bind is None:
        return ""
    bind = get_bind()
    if bind is None:
        return ""
    dialect = getattr(bind, "dialect", None)
    return str(getattr(dialect, "name", "") or "")


@asynccontextmanager
async def catalog_advisory_lock(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    timeout_seconds: int = 2,
) -> AsyncIterator[None]:
    """Serialize catalog writes for one connection.

    MySQL ``GET_LOCK`` is connection-scoped, not transaction-scoped.
    ``Session.commit()`` returns the session's connection to the pool, so
    ``RELEASE_LOCK`` via ``session.execute()`` can run on a different
    connection and leak the named lock onto an idle pooled client. Acquire
    and release on a dedicated Engine connection that stays checked out for
    the whole ``with`` block.
    """
    lock_key = _catalog_lock_key(company_code, connection_id)
    engine = getattr(db_manager, "engine", None)
    engine_dialect = ""
    if engine is not None:
        dialect = getattr(engine, "dialect", None)
        engine_dialect = str(getattr(dialect, "name", "") or "")

    if engine is not None and engine_dialect == "mysql":
        async with engine.connect() as lock_conn:
            result = await lock_conn.execute(
                text("SELECT GET_LOCK(:lock_name, :timeout)"),
                {"lock_name": lock_key, "timeout": int(timeout_seconds)},
            )
            acquired = result.scalar()
            if acquired != 1:
                logger.warning(
                    "MetaKB catalog GET_LOCK failed connection_id=%s lock_key=%s acquired=%s",
                    connection_id,
                    lock_key,
                    acquired,
                )
                raise MetaKBLockContentionError(
                    "Catalog advisory lock unavailable for connection"
                )
            try:
                yield
            except BaseException:
                try:
                    await db.rollback()
                except Exception:
                    logger.warning(
                        "MetaKB catalog advisory lock rollback failed connection_id=%s",
                        connection_id,
                        exc_info=True,
                    )
                raise
            finally:
                try:
                    await lock_conn.execute(
                        text("SELECT RELEASE_LOCK(:lock_name)"),
                        {"lock_name": lock_key},
                    )
                except Exception:
                    logger.warning(
                        "MetaKB catalog advisory lock release failed connection_id=%s lock_key=%s",
                        connection_id,
                        lock_key,
                        exc_info=True,
                    )
        return

    dialect = _session_dialect_name(db)
    if dialect == "mysql":
        result = await db.execute(
            text("SELECT GET_LOCK(:lock_name, :timeout)"),
            {"lock_name": lock_key, "timeout": int(timeout_seconds)},
        )
        acquired = result.scalar()
        if acquired != 1:
            raise MetaKBLockContentionError(
                "Catalog advisory lock unavailable for connection"
            )
        try:
            yield
        except BaseException:
            # Flush/execute failures poison the session; RELEASE_LOCK must run only
            # after rollback or MySQL named locks leak on pooled connections.
            try:
                await db.rollback()
            except Exception:
                logger.warning(
                    "MetaKB catalog advisory lock rollback failed connection_id=%s",
                    connection_id,
                    exc_info=True,
                )
            raise
        finally:
            try:
                await db.execute(
                    text("SELECT RELEASE_LOCK(:lock_name)"),
                    {"lock_name": lock_key},
                )
            except Exception:
                logger.warning(
                    "MetaKB catalog advisory lock release failed connection_id=%s lock_key=%s",
                    connection_id,
                    lock_key,
                    exc_info=True,
                )
        return

    if dialect == "postgresql":
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
            {"lock_key": lock_key},
        )
        yield
        return

    yield
