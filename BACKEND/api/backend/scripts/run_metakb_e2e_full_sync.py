#!/usr/bin/env python3
"""Run MetaKB full catalog sync (metadata + analyze + sensitivity + FieldValues).

Uses the same warehouse env vars as ``run_metakb_e2e_metadata_sync.py``.
Persists catalog to in-memory SQLite unless app MySQL is configured.
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from sqlalchemy import func, select

from core.connection_pool import connection_pool
from metakb.constants import MetaKBSyncMode, MetaKBSyncPhase, MetaKBSyncRunStatus
from metakb.field_values.eligibility import evaluate_field_values_eligibility
from metakb.field_values.service import get_or_create_full_field_values
from metakb.storage.catalog_repository import ensure_catalog_for_connection
from metakb.storage.field_values_repository import count_field_values_for_field
from metakb.storage.reconciliation_repository import allocate_sync_generation
from metakb.storage.run_repository import (
    build_run_key,
    create_run,
    mark_run_finished,
    mark_run_running,
)
from metakb.sync.orchestrator import run_catalog_sync
from models import MetaKBField, MetaKBFieldValue, MetaKBTable

import importlib.util

_e2e_spec = importlib.util.spec_from_file_location(
    "run_metakb_e2e_metadata_sync",
    APP_DIR / "scripts" / "run_metakb_e2e_metadata_sync.py",
)
_e2e = importlib.util.module_from_spec(_e2e_spec)
assert _e2e_spec.loader is not None
_e2e_spec.loader.exec_module(_e2e)

E2E_CONNECTION_ID = _e2e.E2E_CONNECTION_ID
LOCAL_COMPANY_CODE = _e2e.LOCAL_COMPANY_CODE
_build_connection_stub = _e2e._build_connection_stub
_build_local_session = _e2e._build_local_session
_catalog_counts = _e2e._catalog_counts
_connection_details = _e2e._connection_details
_utcnow = _e2e._utcnow
_warehouse_config = _e2e._warehouse_config


async def _field_value_counts(db, database_id: int) -> dict[str, int]:
    total = await db.execute(
        select(func.count())
        .select_from(MetaKBFieldValue)
        .join(MetaKBField, MetaKBField.id == MetaKBFieldValue.field_id)
        .join(MetaKBTable, MetaKBTable.id == MetaKBField.table_id)
        .where(MetaKBTable.database_id == database_id)
    )
    return {"field_values_rows": int(total.scalar() or 0)}


async def _sensitivity_counts(db, database_id: int) -> dict[str, int]:
    safe = await db.execute(
        select(func.count())
        .select_from(MetaKBField)
        .join(MetaKBTable, MetaKBTable.id == MetaKBField.table_id)
        .where(
            MetaKBTable.database_id == database_id,
            MetaKBField.active == 1,
            MetaKBField.sensitivity_status == "safe",
        )
    )
    unknown = await db.execute(
        select(func.count())
        .select_from(MetaKBField)
        .join(MetaKBTable, MetaKBTable.id == MetaKBField.table_id)
        .where(
            MetaKBTable.database_id == database_id,
            MetaKBField.active == 1,
            MetaKBField.sensitivity_status == "unknown",
        )
    )
    return {
        "sensitivity_safe": int(safe.scalar() or 0),
        "sensitivity_unknown": int(unknown.scalar() or 0),
    }


async def _eligibility_summary(db, database_id: int) -> dict[str, int]:
    result = await db.execute(
        select(MetaKBTable, MetaKBField)
        .join(MetaKBField, MetaKBField.table_id == MetaKBTable.id)
        .where(MetaKBTable.database_id == database_id, MetaKBField.active == 1)
    )
    eligible = 0
    reasons: dict[str, int] = {}
    for table, field in result.all():
        outcome = evaluate_field_values_eligibility(field, table=table, connection_active=True)
        if outcome.eligible:
            eligible += 1
        else:
            for reason in outcome.reasons:
                reasons[reason] = reasons.get(reason, 0) + 1
    return {"eligible_fields": eligible, "ineligible_reasons": reasons}


async def _pick_category_field(db, database_id: int) -> MetaKBField | None:
    result = await db.execute(
        select(MetaKBField)
        .join(MetaKBTable, MetaKBTable.id == MetaKBField.table_id)
        .where(
            MetaKBTable.database_id == database_id,
            MetaKBField.active == 1,
            MetaKBField.semantic_type == "type/Category",
        )
        .limit(1)
    )
    return result.scalar_one_or_none()


async def main() -> int:
    cfg = _warehouse_config()
    db = _build_local_session()
    connection = _build_connection_stub(
        host=str(cfg["host"]),
        port=int(cfg["port"]),
        database=str(cfg["database"]),
        username=str(cfg["username"]),
        password=str(cfg["password"]),
        schema_name=str(cfg["schema_name"]),
        connection_name=str(cfg["connection_name"]),
        company_code=LOCAL_COMPANY_CODE,
    )

    catalog = await ensure_catalog_for_connection(db, connection)
    catalog.is_full_sync = 1
    catalog.agent_eager_values = 1
    await db.flush()

    sync_generation = await allocate_sync_generation(db, catalog)
    requested_mode = MetaKBSyncMode.FULL.value
    run_key = build_run_key(
        company_code=LOCAL_COMPANY_CODE,
        connection_id=E2E_CONNECTION_ID,
        requested_mode=requested_mode,
        generation=sync_generation,
        source="e2e:full",
    )
    run = await create_run(
        db,
        run_key=run_key,
        database_id=int(catalog.id),
        company_code=LOCAL_COMPANY_CODE,
        connection_id=E2E_CONNECTION_ID,
        requested_mode=requested_mode,
        generation=sync_generation,
        worker_id="e2e-full-script",
        lock_token="e2e-full",
    )
    await mark_run_running(
        db,
        run,
        current_phase=MetaKBSyncPhase.METADATA.value,
        worker_id="e2e-full-script",
        lock_token="e2e-full",
        now=_utcnow(),
    )
    await db.commit()

    await connection_pool.close_connection(E2E_CONNECTION_ID)
    established = await connection_pool.establish_connection(
        E2E_CONNECTION_ID,
        _connection_details(connection),
    )
    if not established:
        raise SystemExit("Could not establish warehouse pool")

    pool_info = connection_pool.pools[E2E_CONNECTION_ID]
    result = await run_catalog_sync(
        db,
        connection=connection,
        catalog=catalog,
        run=run,
        pool_info=pool_info,
        generation=sync_generation,
        requested_mode=requested_mode,
        refingerprint=False,
    )

    status = (
        MetaKBSyncRunStatus.SUCCEEDED.value
        if result.succeeded
        else MetaKBSyncRunStatus.PARTIAL.value
        if result.partial
        else MetaKBSyncRunStatus.FAILED.value
    )
    await mark_run_finished(
        db,
        run,
        status=status,
        finished_at=_utcnow(),
        error_code=result.error_code,
        error_safe=result.error_safe,
        counters=result.counters,
    )
    await db.commit()

    counts = await _catalog_counts(db, int(catalog.id))
    sensitivity = await _sensitivity_counts(db, int(catalog.id))
    eligibility = await _eligibility_summary(db, int(catalog.id))
    fv_counts = await _field_value_counts(db, int(catalog.id))

    on_demand_error = None
    category_field = await _pick_category_field(db, int(catalog.id))
    if category_field is not None:
        table_row = await db.get(MetaKBTable, int(category_field.table_id))
        on_demand_eligibility = evaluate_field_values_eligibility(
            category_field,
            table=table_row,
            connection_active=True,
        )
        fv_counts["on_demand_eligibility"] = {
            "eligible": on_demand_eligibility.eligible,
            "reasons": list(on_demand_eligibility.reasons),
        }
        if on_demand_eligibility.eligible:
            on_demand = await get_or_create_full_field_values(
                db,
                field_id=int(category_field.id),
                connection=connection,
                catalog=catalog,
                pool_info=pool_info,
            )
            await db.commit()
            fv_counts["on_demand_field_id"] = int(category_field.id)
            fv_counts["on_demand_value_count"] = len(on_demand.values)
            fv_counts["on_demand_from_cache"] = int(on_demand.from_cache)
            fv_counts["on_demand_warehouse_fetched"] = int(on_demand.warehouse_fetched)
            fv_counts["on_demand_has_more"] = int(on_demand.has_more_values)
            fv_counts["persisted_rows"] = await count_field_values_for_field(
                db, int(category_field.id)
            )
        else:
            on_demand_error = f"category field ineligible: {on_demand_eligibility.reasons}"

    await connection_pool.close_connection(E2E_CONNECTION_ID)

    print("=== MetaKB E2E FULL sync (phases 1-5) ===")
    print(f"sync_succeeded: {result.succeeded}")
    print(f"sync_partial: {result.partial}")
    print(f"analyze_ran: {result.analyze_ran}")
    print(f"sensitivity_ran: {result.sensitivity_ran}")
    print(f"field_values_ran: {result.field_values_ran}")
    print(f"error_code: {result.error_code}")
    print(f"error_safe: {result.error_safe}")
    print(f"initial_sync_status: {catalog.initial_sync_status}")
    print(f"completed_generation: {catalog.completed_generation}")
    print(f"last_field_values_sync_at: {catalog.last_field_values_sync_at}")
    print(f"catalog_counts: {counts}")
    print(f"sensitivity_counts: {sensitivity}")
    print(f"field_values_counts: {fv_counts}")
    print(
        f"eligibility_summary: eligible_fields={eligibility['eligible_fields']} "
        f"reasons={eligibility['ineligible_reasons']}"
    )
    if category_field is not None:
        print(
            f"on_demand_test_field: {category_field.name} "
            f"semantic_type={category_field.semantic_type} "
            f"sensitivity={category_field.sensitivity_status} "
            f"has_field_values={category_field.has_field_values}"
        )
        if on_demand_error:
            print(f"on_demand_error: {on_demand_error}")
    else:
        print("on_demand_test_field: none (no type/Category field found)")
    if result.counters:
        print(f"counters: {result.counters}")

    return 0 if result.succeeded else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
