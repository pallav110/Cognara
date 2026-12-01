"""On-demand FieldValues get-or-create service."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from metakb.errors import MetaKBError, MetaKBFieldValuesNotEligibleError
from metakb.field_values.eligibility import evaluate_field_values_eligibility
from metakb.field_values.fetch import (
    distinct_batch_field_from_catalog,
    fetch_distinct_batch_async,
)
from metakb.field_values.in_flight import run_deduplicated_field_fetch
from metakb.observability.safe_logging import format_field_reference, safe_exception_summary
from metakb.storage.field_values_repository import (
    FieldValuesContext,
    field_values_cache_is_active,
    load_field_values_context,
    load_full_field_value_for_field,
    persist_fetched_field_values,
    quarantine_ineligible_field_values,
    touch_field_values_last_used_at,
)
from models import Connection, MetaKBDatabase, MetaKBFieldValue

logger = logging.getLogger(__name__)


class MetaKBFieldValuesFetchFailedError(MetaKBError):
    code = "field_values_fetch_failed"


@dataclass(frozen=True, slots=True)
class FullFieldValuesResult:
    field_id: int
    values: tuple[Any, ...]
    values_json: str
    has_more_values: bool
    from_cache: bool
    warehouse_fetched: bool


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _parse_values_json(values_json: str) -> tuple[Any, ...]:
    try:
        parsed = json.loads(values_json or "[]")
    except json.JSONDecodeError:
        return ()
    if not isinstance(parsed, list):
        return ()
    return tuple(parsed)


def _result_from_row(
    field_id: int,
    row: MetaKBFieldValue,
    *,
    from_cache: bool,
    warehouse_fetched: bool,
) -> FullFieldValuesResult:
    return FullFieldValuesResult(
        field_id=int(field_id),
        values=_parse_values_json(str(row.values_json or "[]")),
        values_json=str(row.values_json or "[]"),
        has_more_values=bool(int(row.has_more_values or 0)),
        from_cache=from_cache,
        warehouse_fetched=warehouse_fetched,
    )


async def _require_eligibility_or_quarantine(
    db: AsyncSession,
    ctx: FieldValuesContext,
    *,
    connection_active: bool,
) -> None:
    eligibility = evaluate_field_values_eligibility(
        ctx.field,
        table=ctx.table,
        connection_active=connection_active,
    )
    if not eligibility.eligible:
        await quarantine_ineligible_field_values(
            db,
            ctx.field,
            table=ctx.table,
            connection_active=connection_active,
        )
        raise MetaKBFieldValuesNotEligibleError("Field is not eligible for FieldValues")


async def _fetch_distinct_values_from_warehouse(
    *,
    ctx: FieldValuesContext,
    connection: Connection,
    pool_info: dict[str, Any],
) -> tuple[Any, ...]:
    distinct_field = distinct_batch_field_from_catalog(ctx.field)
    outcome = await fetch_distinct_batch_async(
        pool_info["pool"],
        str(ctx.catalog.engine),
        schema_name=str(ctx.table.schema_name or ""),
        table_name=str(ctx.table.name or ""),
        fields=[distinct_field],
        statement_timeout_ms=getattr(connection, "statement_timeout_ms", None),
    )
    if not outcome.succeeded:
        raise MetaKBFieldValuesFetchFailedError(
            outcome.error_safe or "Warehouse FieldValues fetch failed",
            code="field_values_fetch_failed",
        )
    result = outcome.results.get(int(ctx.field.id))
    return tuple(result.values) if result is not None else ()


async def _persist_and_return(
    db: AsyncSession,
    *,
    ctx: FieldValuesContext,
    raw_values: tuple[Any, ...],
    existing: MetaKBFieldValue | None,
    warehouse_fetched: bool,
) -> FullFieldValuesResult:
    try:
        await persist_fetched_field_values(
            db,
            ctx.field,
            table=ctx.table,
            connection_active=bool(int(getattr(ctx.catalog, "is_active", 0) or 0) == 1),
            raw_values=raw_values,
            existing=existing,
        )
    except Exception as exc:
        logger.warning(
            "MetaKB FieldValues on-demand persistence failed %s error_type=%s",
            format_field_reference(
                field_id=getattr(ctx.field, "id", None),
                table_id=getattr(ctx.table, "id", None),
            ),
            safe_exception_summary(exc),
        )
        if existing is not None:
            touched = await touch_field_values_last_used_at(db, existing)
            return _result_from_row(
                int(ctx.field.id),
                touched,
                from_cache=True,
                warehouse_fetched=False,
            )
        raise

    row = await load_full_field_value_for_field(db, int(ctx.field.id))
    if row is None:
        return FullFieldValuesResult(
            field_id=int(ctx.field.id),
            values=(),
            values_json="[]",
            has_more_values=False,
            from_cache=False,
            warehouse_fetched=warehouse_fetched,
        )

    touched = await touch_field_values_last_used_at(db, row)
    return _result_from_row(
        int(ctx.field.id),
        touched,
        from_cache=False,
        warehouse_fetched=warehouse_fetched,
    )


async def get_or_create_full_field_values(
    db: AsyncSession,
    *,
    field_id: int,
    connection: Connection,
    catalog: MetaKBDatabase,
    pool_info: dict[str, Any],
) -> FullFieldValuesResult:
    """Return cached full FieldValues or fetch, persist, and return them.

    Active cache rows (``last_used_at`` within 14 days) are returned immediately
    and have their activity timestamp bumped. Missing or inactive rows trigger a
    single-field warehouse distinct query. Concurrent callers for the same field
    share one in-flight warehouse fetch; each caller persists on its own session.
    """
    company_code = str(getattr(connection, "company_code", "") or "")
    if not company_code:
        raise MetaKBError("connection.company_code is required", code="connection_not_found")

    ctx = await load_field_values_context(
        db,
        int(field_id),
        company_code=company_code,
        connection_id=int(connection.id),
    )
    connection_active = bool(int(getattr(catalog, "is_active", 0) or 0) == 1)
    await _require_eligibility_or_quarantine(
        db,
        ctx,
        connection_active=connection_active,
    )

    existing = ctx.existing
    if existing is not None and field_values_cache_is_active(existing):
        touched = await touch_field_values_last_used_at(db, existing)
        return _result_from_row(
            int(ctx.field.id),
            touched,
            from_cache=True,
            warehouse_fetched=False,
        )

    try:
        raw_values = await run_deduplicated_field_fetch(
            int(ctx.field.id),
            lambda: _fetch_distinct_values_from_warehouse(
                ctx=ctx,
                connection=connection,
                pool_info=pool_info,
            ),
        )
    except MetaKBFieldValuesFetchFailedError:
        if existing is not None:
            logger.info(
                "MetaKB FieldValues on-demand fetch failed; preserving cache %s",
                format_field_reference(
                    field_id=getattr(ctx.field, "id", None),
                    table_id=getattr(ctx.table, "id", None),
                ),
            )
            touched = await touch_field_values_last_used_at(db, existing)
            return _result_from_row(
                int(ctx.field.id),
                touched,
                from_cache=True,
                warehouse_fetched=False,
            )
        raise

    return await _persist_and_return(
        db,
        ctx=ctx,
        raw_values=raw_values,
        existing=existing,
        warehouse_fetched=True,
    )


__all__ = [
    "FullFieldValuesResult",
    "MetaKBFieldValuesFetchFailedError",
    "get_or_create_full_field_values",
]
