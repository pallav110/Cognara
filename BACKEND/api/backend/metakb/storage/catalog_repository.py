"""MetaKB catalog repository."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import and_, select, text, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import db_manager
from metakb.constants import MetaKBInitialSyncStatus
from metakb.errors import MetaKBLockContentionError, is_db_lock_contention
from metakb.jobs.catalog_lock import catalog_advisory_lock
from metakb.observability.step_logger import log_metakb_event
from metakb.scheduler.cron import (
    ensure_catalog_schedule_fields,
    generate_catalog_schedule_crons,
    initial_schedule_timestamps,
    parse_daily_cron,
    recompute_catalog_schedule_due_times,
)
from metakb.settings import (
    METAKB_AGENT_EAGER_VALUES_DEFAULT,
    METAKB_FULL_SYNC_ON_CONNECT_DEFAULT,
)
from metakb.storage.identity import (
    auto_sync_connection_sql_conditions,
    compute_visibility_fingerprint,
    is_metakb_auto_sync_allowed,
    normalize_engine,
)
from models import Connection, MetaKBDatabase


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def get_catalog_by_connection(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
) -> Optional[MetaKBDatabase]:
    result = await db.execute(
        select(MetaKBDatabase)
        .where(
            MetaKBDatabase.company_code == company_code,
            MetaKBDatabase.connection_id == connection_id,
        )
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def reload_catalog_row(
    db: AsyncSession,
    catalog_id: int,
) -> Optional[MetaKBDatabase]:
    """Re-load a catalog row without ``db.refresh`` (safe after commits / thread phases)."""
    result = await db.execute(
        select(MetaKBDatabase).where(MetaKBDatabase.id == int(catalog_id))
    )
    return result.scalar_one_or_none()


async def ensure_catalog_for_connection(
    db: AsyncSession,
    connection: Any,
) -> MetaKBDatabase:
    company_code = getattr(connection, "company_code", None)
    if not company_code:
        raise ValueError("connection.company_code is required for MetaKB catalog")

    existing = await get_catalog_by_connection(
        db,
        company_code=company_code,
        connection_id=int(connection.id),
    )
    fingerprint = compute_visibility_fingerprint(connection)
    engine = normalize_engine(getattr(connection, "type", None))

    if existing is not None:
        existing.engine = engine
        existing.visibility_fingerprint = fingerprint
        existing.is_active = 1
        ensure_catalog_schedule_fields(existing)
        return existing

    metadata_cron, field_values_cron = generate_catalog_schedule_crons()
    next_metadata_sync_at, next_field_values_sync_at = initial_schedule_timestamps(
        metadata_cron,
        field_values_cron,
    )
    catalog = MetaKBDatabase(
        company_code=company_code,
        connection_id=int(connection.id),
        engine=engine,
        visibility_fingerprint=fingerprint,
        is_active=1,
        is_full_sync=1 if METAKB_FULL_SYNC_ON_CONNECT_DEFAULT else 0,
        agent_eager_values=1 if METAKB_AGENT_EAGER_VALUES_DEFAULT else 0,
        initial_sync_status=MetaKBInitialSyncStatus.PENDING.value,
        metadata_schedule_cron=metadata_cron,
        field_values_schedule_cron=field_values_cron,
        next_metadata_sync_at=next_metadata_sync_at,
        next_field_values_sync_at=next_field_values_sync_at,
    )
    db.add(catalog)
    await db.flush()
    return catalog


async def set_catalog_lock_wait_timeout(db: AsyncSession, *, seconds: int) -> None:
    get_bind = getattr(db, "get_bind", None)
    if get_bind is None:
        return
    bind = get_bind()
    dialect = bind.dialect.name if bind is not None else ""
    if dialect == "mysql":
        await db.execute(text(f"SET SESSION innodb_lock_wait_timeout = {int(seconds)}"))
    elif dialect == "postgresql":
        await db.execute(text(f"SET lock_timeout = '{int(seconds)}s'"))


async def ensure_catalog_committed(connection: Any) -> int:
    """Register or refresh catalog in a dedicated short transaction.

    Returns the catalog row id only — never a detached ORM instance.
    """
    company_code = getattr(connection, "company_code", None)
    if not company_code:
        raise ValueError("connection.company_code is required for MetaKB catalog")
    connection_id = int(connection.id)

    try:
        async with db_manager.SessionLocal() as db:
            await set_catalog_lock_wait_timeout(db, seconds=2)
            async with catalog_advisory_lock(
                db,
                company_code=company_code,
                connection_id=connection_id,
                timeout_seconds=2,
            ):
                catalog = await ensure_catalog_for_connection(db, connection)
                await db.commit()
                catalog_id = int(catalog.id)
            await log_metakb_event(
                "catalog_ensure_committed",
                step="catalog.ensure_committed",
                company_code=company_code,
                connection_id=connection_id,
                catalog_id=catalog_id,
            )
            return catalog_id
    except IntegrityError:
        async with db_manager.SessionLocal() as db:
            async with catalog_advisory_lock(
                db,
                company_code=company_code,
                connection_id=connection_id,
                timeout_seconds=2,
            ):
                catalog = await get_catalog_by_connection(
                    db,
                    company_code=company_code,
                    connection_id=connection_id,
                )
                if catalog is None:
                    raise
                catalog = await ensure_catalog_for_connection(db, connection)
                await db.commit()
                catalog_id = int(catalog.id)
            await log_metakb_event(
                "catalog_ensure_committed",
                step="catalog.ensure_committed",
                company_code=company_code,
                connection_id=connection_id,
                catalog_id=catalog_id,
            )
            return catalog_id
    except OperationalError as exc:
        if is_db_lock_contention(exc):
            raise MetaKBLockContentionError(
                "Catalog ensure blocked by concurrent registration"
            ) from exc
        raise


async def deactivate_catalog(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
) -> Optional[MetaKBDatabase]:
    catalog = await get_catalog_by_connection(
        db,
        company_code=company_code,
        connection_id=connection_id,
    )
    if catalog is None:
        return None
    catalog.is_active = 0
    return catalog


async def mark_catalog_visibility_changed(
    db: AsyncSession,
    catalog: MetaKBDatabase,
    connection: Any,
) -> MetaKBDatabase:
    catalog.visibility_fingerprint = compute_visibility_fingerprint(connection)
    catalog.engine = normalize_engine(getattr(connection, "type", None))
    catalog.initial_sync_status = MetaKBInitialSyncStatus.PENDING.value
    catalog.current_generation = int(catalog.current_generation or 0) + 1
    return catalog


async def touch_catalog_probe_success(
    db: AsyncSession,
    catalog: MetaKBDatabase,
) -> MetaKBDatabase:
    catalog.initial_sync_status = MetaKBInitialSyncStatus.PENDING.value
    return catalog


def _catalog_connection_join():
    return and_(
        Connection.id == MetaKBDatabase.connection_id,
        Connection.company_code == MetaKBDatabase.company_code,
    )


async def _list_due_catalogs_by_schedule_column(
    db: AsyncSession,
    *,
    now: datetime,
    limit: int,
    due_column,
) -> list[tuple[MetaKBDatabase, Connection]]:
    """Discover due catalogs with a non-locking read, then lock rows by primary key."""
    join_on = _catalog_connection_join()
    base_filters = (
        MetaKBDatabase.is_active == 1,
        Connection.is_deleted == 0,
        due_column.is_not(None),
        due_column <= now,
        *auto_sync_connection_sql_conditions(Connection, now=now),
    )
    candidate_limit = max(limit * 3, limit)

    candidate_result = await db.execute(
        select(MetaKBDatabase.id)
        .join(Connection, join_on)
        .where(*base_filters)
        .order_by(due_column)
        .limit(candidate_limit)
    )
    candidate_ids = list(candidate_result.scalars().all())
    if not candidate_ids:
        return []

    result = await db.execute(
        select(MetaKBDatabase, Connection)
        .join(Connection, join_on)
        .where(
            MetaKBDatabase.id.in_(candidate_ids),
            *base_filters,
        )
        .order_by(due_column)
        .with_for_update(of=MetaKBDatabase, skip_locked=True)
    )
    rows: list[tuple[MetaKBDatabase, Connection]] = []
    for catalog, connection in result.all():
        if not is_metakb_auto_sync_allowed(connection, now=now):
            continue
        rows.append((catalog, connection))
        if len(rows) >= limit:
            break
    return rows


async def list_due_metadata_catalogs(
    db: AsyncSession,
    *,
    now: datetime,
    limit: int,
) -> list[tuple[MetaKBDatabase, Connection]]:
    """Return active catalogs due for metadata sync with their connections."""
    return await _list_due_catalogs_by_schedule_column(
        db,
        now=now,
        limit=limit,
        due_column=MetaKBDatabase.next_metadata_sync_at,
    )


async def list_due_field_values_catalogs(
    db: AsyncSession,
    *,
    now: datetime,
    limit: int,
) -> list[tuple[MetaKBDatabase, Connection]]:
    """Return active catalogs due for FieldValues refresh with their connections."""
    return await _list_due_catalogs_by_schedule_column(
        db,
        now=now,
        limit=limit,
        due_column=MetaKBDatabase.next_field_values_sync_at,
    )


async def apply_catalog_schedule_config(
    db: AsyncSession,
    catalog: MetaKBDatabase,
    *,
    metadata_schedule_cron: str | None = None,
    field_values_schedule_cron: str | None = None,
    is_full_sync: bool | None = None,
    agent_eager_values: bool | None = None,
    now: datetime | None = None,
) -> MetaKBDatabase:
    """Update persisted catalog schedule/config and recompute due timestamps."""
    if metadata_schedule_cron is not None:
        parse_daily_cron(metadata_schedule_cron)
        catalog.metadata_schedule_cron = metadata_schedule_cron
    if field_values_schedule_cron is not None:
        parse_daily_cron(field_values_schedule_cron)
        catalog.field_values_schedule_cron = field_values_schedule_cron
    if is_full_sync is not None:
        catalog.is_full_sync = 1 if is_full_sync else 0
    if agent_eager_values is not None:
        catalog.agent_eager_values = 1 if agent_eager_values else 0

    recompute_catalog_schedule_due_times(catalog, now=now or _utcnow())
    await db.flush()
    return catalog


async def set_catalog_schedule_timestamps(
    db: AsyncSession,
    catalog_id: int,
    *,
    next_metadata_sync_at: datetime | None = None,
    next_field_values_sync_at: datetime | None = None,
) -> None:
    values: dict[str, Any] = {}
    if next_metadata_sync_at is not None:
        values["next_metadata_sync_at"] = next_metadata_sync_at
    if next_field_values_sync_at is not None:
        values["next_field_values_sync_at"] = next_field_values_sync_at
    if not values:
        return
    await db.execute(
        update(MetaKBDatabase).where(MetaKBDatabase.id == catalog_id).values(**values)
    )
