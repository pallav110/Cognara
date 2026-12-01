"""Catalog row mutations with advisory locking and lock-contention retry."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any, TypeVar

from sqlalchemy import inspect as sa_inspect, select
from sqlalchemy.exc import NoInspectionAvailable
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import db_manager
from metakb.errors import MetaKBLockContentionError, is_db_lock_contention
from metakb.orm_utils import stable_orm_pk
from models import MetaKBDatabase
from metakb.jobs.catalog_lock import catalog_advisory_lock
from metakb.storage.catalog_repository import set_catalog_lock_wait_timeout

logger = logging.getLogger(__name__)

T = TypeVar("T")

_CATALOG_LOCK_WAIT_SECONDS = 5
_CATALOG_FLUSH_MAX_ATTEMPTS = 3


def _catalog_mutation_session():
    """Open a dedicated DB session for catalog row writes (patchable in tests)."""
    return db_manager.SessionLocal()


_CATALOG_MUTABLE_COLUMNS = (
    "current_generation",
    "completed_generation",
    "initial_sync_status",
    "database_version_json",
    "database_timezone",
    "last_metadata_sync_at",
    "last_analyze_at",
    "last_field_values_sync_at",
    "visibility_fingerprint",
)


async def _load_catalog_scope(
    db: AsyncSession,
    catalog: Any,
) -> tuple[int, str, int]:
    """Resolve catalog scope from the database without lazy-loading expired ORM state."""
    catalog_id = stable_orm_pk(catalog)
    result = await db.execute(
        select(MetaKBDatabase.company_code, MetaKBDatabase.connection_id).where(
            MetaKBDatabase.id == catalog_id
        )
    )
    row = result.one_or_none()
    if row is not None:
        company_code, connection_id = row
    else:
        company_code = getattr(catalog, "company_code", None)
        connection_id = getattr(catalog, "connection_id", None)
    if not company_code or connection_id is None:
        raise RuntimeError(f"MetaKB catalog missing catalog_id={catalog_id}")
    return catalog_id, str(company_code), int(connection_id)


def _unexpire_catalog_columns(catalog: Any) -> None:
    """Clear expired-attribute tracking after in-place column reload."""
    try:
        state = sa_inspect(catalog)
    except NoInspectionAvailable:
        return
    state.expired = False
    state.expired_attributes.clear()


def _copy_catalog_columns(source: Any, dest: Any) -> None:
    for col in _CATALOG_MUTABLE_COLUMNS:
        setattr(dest, col, getattr(source, col, None))


async def flush_catalog_mutation(
    db: AsyncSession,
    catalog: Any,
    *,
    apply: Callable[[], T],
    max_attempts: int = _CATALOG_FLUSH_MAX_ATTEMPTS,
    commit: bool = True,
) -> T:
    """Apply in-memory catalog changes in a dedicated short-lived DB session.

    Catalog row updates never run on the caller's session so long-lived worker
    transactions cannot hold stale MVCC snapshots or row locks on metakb_databases.
    """
    catalog_id, company_code, connection_id = await _load_catalog_scope(db, catalog)
    last_exc: BaseException | None = None

    for attempt in range(max_attempts):
        try:
            async with _catalog_mutation_session() as short_db:
                await set_catalog_lock_wait_timeout(
                    short_db,
                    seconds=_CATALOG_LOCK_WAIT_SECONDS,
                )
                async with catalog_advisory_lock(
                    short_db,
                    company_code=company_code,
                    connection_id=connection_id,
                    timeout_seconds=_CATALOG_LOCK_WAIT_SECONDS,
                ):
                    row = await short_db.get(MetaKBDatabase, catalog_id)
                    if row is None:
                        raise RuntimeError(f"MetaKB catalog missing catalog_id={catalog_id}")

                    _copy_catalog_columns(row, catalog)
                    result = apply()
                    _copy_catalog_columns(catalog, row)

                    if commit:
                        await short_db.commit()
                    else:
                        await short_db.flush()

            try:
                db.expunge(catalog)
            except Exception:
                pass
            _unexpire_catalog_columns(catalog)
            return result
        except Exception as exc:
            if not (
                is_db_lock_contention(exc)
                or isinstance(exc, MetaKBLockContentionError)
            ):
                raise
            last_exc = exc
            if attempt + 1 >= max_attempts:
                break
            logger.warning(
                "MetaKB catalog flush retry catalog connection_id=%s attempt=%s",
                connection_id,
                attempt + 1,
            )
            await asyncio.sleep(0.05 * (attempt + 1))

    raise MetaKBLockContentionError(
        "Catalog row update blocked by concurrent writers"
    ) from last_exc
