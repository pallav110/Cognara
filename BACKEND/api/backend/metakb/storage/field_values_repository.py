"""FieldValues persistence helpers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from metakb.constants import ACTIVE_FIELD_VALUES_CUTOFF_DAYS
from metakb.drivers.identifiers import normalize_schema_name
from metakb.errors import MetaKBError, MetaKBFieldValuesNotEligibleError
from metakb.field_values.eligibility import evaluate_field_values_eligibility, field_values_eligible
from models import MetaKBDatabase, MetaKBField, MetaKBFieldValue, MetaKBTable


@dataclass(frozen=True, slots=True)
class FieldValuesContext:
    catalog: MetaKBDatabase
    table: MetaKBTable
    field: MetaKBField
    existing: MetaKBFieldValue | None


@dataclass(frozen=True, slots=True)
class FieldValuesPersistOutcome:
    action: str


@dataclass(frozen=True, slots=True)
class FieldValuesWorkItem:
    table: MetaKBTable
    field: MetaKBField
    existing: MetaKBFieldValue | None
    create: bool = False
    refresh: bool = False


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def delete_field_values_for_field(db: AsyncSession, field_id: int) -> int:
    result = await db.execute(
        delete(MetaKBFieldValue).where(MetaKBFieldValue.field_id == int(field_id))
    )
    return int(result.rowcount or 0)


async def count_field_values_for_field(db: AsyncSession, field_id: int) -> int:
    result = await db.execute(
        select(func.count())
        .select_from(MetaKBFieldValue)
        .where(MetaKBFieldValue.field_id == int(field_id))
    )
    return int(result.scalar_one() or 0)


def _require_field_values_eligibility(
    field: Any,
    *,
    table: Any | None = None,
    connection_active: bool = True,
) -> None:
    eligibility = evaluate_field_values_eligibility(
        field,
        table=table,
        connection_active=connection_active,
    )
    if not eligibility.eligible:
        raise MetaKBFieldValuesNotEligibleError("Field is not eligible for FieldValues")


async def upsert_field_values(
    db: AsyncSession,
    field: Any,
    *,
    table: Any | None = None,
    connection_active: bool = True,
    value_type: str = "full",
    values_json: str,
    has_more_values: bool = False,
    values_hash: str | None = None,
) -> MetaKBFieldValue:
    """Create or update cached FieldValues after eligibility enforcement."""
    _require_field_values_eligibility(
        field,
        table=table,
        connection_active=connection_active,
    )

    result = await db.execute(
        select(MetaKBFieldValue).where(
            MetaKBFieldValue.field_id == int(field.id),
            MetaKBFieldValue.value_type == str(value_type),
        )
    )
    row = result.scalar_one_or_none()
    if row is None:
        row = MetaKBFieldValue(
            field_id=int(field.id),
            value_type=str(value_type),
            values_json=values_json,
            has_more_values=1 if has_more_values else 0,
            values_hash=values_hash,
        )
        db.add(row)
    else:
        row.values_json = values_json
        row.has_more_values = 1 if has_more_values else 0
        row.values_hash = values_hash
    await db.flush()
    return row


async def quarantine_ineligible_field_values(
    db: AsyncSession,
    field: Any,
    *,
    table: Any | None = None,
    connection_active: bool = True,
) -> int:
    """Delete cached values when a field no longer satisfies eligibility."""
    eligibility = evaluate_field_values_eligibility(
        field,
        table=table,
        connection_active=connection_active,
    )
    if eligibility.eligible:
        return 0
    return await delete_field_values_for_field(db, int(field.id))


async def load_field_values_context(
    db: AsyncSession,
    field_id: int,
    *,
    company_code: str,
    connection_id: int,
) -> FieldValuesContext:
    """Load catalog field context scoped to one tenant connection."""
    result = await db.execute(
        select(MetaKBDatabase, MetaKBTable, MetaKBField)
        .join(MetaKBTable, MetaKBTable.database_id == MetaKBDatabase.id)
        .join(MetaKBField, MetaKBField.table_id == MetaKBTable.id)
        .where(
            MetaKBField.id == int(field_id),
            MetaKBDatabase.company_code == str(company_code),
            MetaKBDatabase.connection_id == int(connection_id),
        )
    )
    row = result.one_or_none()
    if row is None:
        raise MetaKBError("Field not found for connection", code="field_not_found")

    catalog, table, field = row
    existing_rows = await load_full_field_values_for_fields(db, [int(field.id)])
    return FieldValuesContext(
        catalog=catalog,
        table=table,
        field=field,
        existing=existing_rows.get(int(field.id)),
    )


async def load_full_field_value_for_field(
    db: AsyncSession,
    field_id: int,
) -> MetaKBFieldValue | None:
    rows = await load_full_field_values_for_fields(db, [int(field_id)])
    return rows.get(int(field_id))


def field_values_cache_is_active(
    existing: MetaKBFieldValue | None,
    *,
    now: datetime | None = None,
    cutoff_days: int = ACTIVE_FIELD_VALUES_CUTOFF_DAYS,
) -> bool:
    """Return True when cached full FieldValues were used within the activity window."""
    if existing is None:
        return False
    last_used_at = getattr(existing, "last_used_at", None)
    if last_used_at is None:
        return False
    cutoff = _field_values_cutoff_at(now=now, cutoff_days=cutoff_days)
    return last_used_at >= cutoff


async def touch_field_values_last_used_at(
    db: AsyncSession,
    field_value: MetaKBFieldValue,
    *,
    touched_at: datetime | None = None,
) -> MetaKBFieldValue:
    """Record on-demand or API access so scheduled refresh can prioritize the row."""
    field_value.last_used_at = touched_at or _utcnow()
    await db.flush()
    return field_value


async def load_full_field_values_for_fields(
    db: AsyncSession,
    field_ids: Sequence[int],
) -> dict[int, MetaKBFieldValue]:
    if not field_ids:
        return {}
    result = await db.execute(
        select(MetaKBFieldValue).where(
            MetaKBFieldValue.field_id.in_([int(field_id) for field_id in field_ids]),
            MetaKBFieldValue.value_type == "full",
        )
    )
    return {int(row.field_id): row for row in result.scalars().all()}


async def load_cached_field_value_rows(
    db: AsyncSession,
    database_id: int,
    *,
    schema_filter: str | None = None,
) -> list[tuple[MetaKBTable, MetaKBField, MetaKBFieldValue]]:
    conditions = [
        MetaKBTable.database_id == int(database_id),
        MetaKBTable.active == 1,
        MetaKBField.active == 1,
    ]
    bound_schema = normalize_schema_name(schema_filter) or None
    if bound_schema:
        conditions.append(MetaKBTable.schema_name == bound_schema)

    result = await db.execute(
        select(MetaKBTable, MetaKBField, MetaKBFieldValue)
        .join(MetaKBField, MetaKBField.table_id == MetaKBTable.id)
        .join(
            MetaKBFieldValue,
            MetaKBFieldValue.field_id == MetaKBField.id,
        )
        .where(
            *conditions,
            MetaKBFieldValue.value_type == "full",
        )
        .order_by(MetaKBTable.schema_name, MetaKBTable.name, MetaKBField.database_position)
    )
    return [(table, field, field_value) for table, field, field_value in result.all()]


async def load_fields_missing_field_values(
    db: AsyncSession,
    database_id: int,
    *,
    schema_filter: str | None = None,
) -> list[tuple[MetaKBTable, MetaKBField]]:
    conditions = [
        MetaKBTable.database_id == int(database_id),
        MetaKBTable.active == 1,
        MetaKBField.active == 1,
    ]
    bound_schema = normalize_schema_name(schema_filter) or None
    if bound_schema:
        conditions.append(MetaKBTable.schema_name == bound_schema)

    existing_field_ids = select(MetaKBFieldValue.field_id).where(
        MetaKBFieldValue.value_type == "full",
    )
    result = await db.execute(
        select(MetaKBTable, MetaKBField)
        .join(MetaKBField, MetaKBField.table_id == MetaKBTable.id)
        .where(
            *conditions,
            MetaKBField.id.not_in(existing_field_ids),
        )
        .order_by(MetaKBTable.schema_name, MetaKBTable.name, MetaKBField.database_position)
    )
    return [(table, field) for table, field in result.all()]


def _field_values_cutoff_at(
    *,
    now: datetime | None = None,
    cutoff_days: int = ACTIVE_FIELD_VALUES_CUTOFF_DAYS,
) -> datetime:
    current = now or _utcnow()
    return current - timedelta(days=int(cutoff_days))


def build_field_values_work_items(
    *,
    cached_rows: Sequence[tuple[MetaKBTable, MetaKBField, MetaKBFieldValue]],
    missing_rows: Sequence[tuple[MetaKBTable, MetaKBField]],
    connection_active: bool = True,
    eager_create: bool = False,
    cutoff_at: datetime | None = None,
) -> list[FieldValuesWorkItem]:
    """Select refresh and optional eager-create targets for one sync pass."""
    cutoff = cutoff_at or _field_values_cutoff_at()
    work_by_field_id: dict[int, FieldValuesWorkItem] = {}

    for table, field, existing in cached_rows:
        if not field_values_eligible(field, table=table, connection_active=connection_active):
            continue
        last_used_at = getattr(existing, "last_used_at", None)
        if last_used_at is None or last_used_at < cutoff:
            continue
        work_by_field_id[int(field.id)] = FieldValuesWorkItem(
            table=table,
            field=field,
            existing=existing,
            refresh=True,
        )

    if eager_create:
        for table, field in missing_rows:
            if int(field.id) in work_by_field_id:
                continue
            if not field_values_eligible(field, table=table, connection_active=connection_active):
                continue
            work_by_field_id[int(field.id)] = FieldValuesWorkItem(
                table=table,
                field=field,
                existing=None,
                create=True,
            )

    return sorted(
        work_by_field_id.values(),
        key=lambda item: (
            str(item.table.schema_name or ""),
            str(item.table.name or ""),
            int(getattr(item.field, "database_position", 0) or 0),
            str(item.field.name or ""),
        ),
    )


async def quarantine_ineligible_cached_field_values(
    db: AsyncSession,
    database_id: int,
    *,
    schema_filter: str | None = None,
    connection_active: bool = True,
) -> int:
    deleted = 0
    for table, field, _existing in await load_cached_field_value_rows(
        db,
        database_id,
        schema_filter=schema_filter,
    ):
        deleted += await quarantine_ineligible_field_values(
            db,
            field,
            table=table,
            connection_active=connection_active,
        )
    return deleted


async def persist_fetched_field_values(
    db: AsyncSession,
    field: Any,
    *,
    table: Any | None = None,
    connection_active: bool = True,
    raw_values: Sequence[Any],
    existing: MetaKBFieldValue | None = None,
) -> FieldValuesPersistOutcome:
    """Normalize fetched values and create, update, skip, or delete cache rows."""
    from metakb.field_values.persistence import prepare_field_values_persistence

    plan = prepare_field_values_persistence(
        base_type=str(getattr(field, "base_type", "") or ""),
        raw_values=raw_values,
        existing_values_json=getattr(existing, "values_json", None) if existing else None,
        existing_values_hash=getattr(existing, "values_hash", None) if existing else None,
        existing_has_more_values=bool(int(getattr(existing, "has_more_values", 0) or 0))
        if existing is not None
        else None,
    )

    if plan.should_skip:
        return FieldValuesPersistOutcome(action="skipped")

    if plan.should_delete:
        if existing is not None:
            await delete_field_values_for_field(db, int(field.id))
            return FieldValuesPersistOutcome(action="deleted")
        return FieldValuesPersistOutcome(action="skipped")

    await upsert_field_values(
        db,
        field,
        table=table,
        connection_active=connection_active,
        values_json=plan.values_json,
        has_more_values=plan.has_more_values,
        values_hash=plan.values_hash,
    )
    if existing is None:
        return FieldValuesPersistOutcome(action="created")
    return FieldValuesPersistOutcome(action="updated")
