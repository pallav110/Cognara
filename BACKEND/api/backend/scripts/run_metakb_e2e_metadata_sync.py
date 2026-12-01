#!/usr/bin/env python3
"""Run MetaKB catalog sync (metadata + analyze) end-to-end against a warehouse connection.

Warehouse credentials (never commit secrets):

  METAKB_E2E_MYSQL_HOST
  METAKB_E2E_MYSQL_PORT        (default: 3306)
  METAKB_E2E_MYSQL_USER
  METAKB_E2E_MYSQL_PASSWORD
  METAKB_E2E_MYSQL_DATABASE
  METAKB_E2E_MYSQL_SCHEMA      (optional; defaults to database name)
  METAKB_E2E_CONNECTION_NAME   (optional; default: MetaKB E2E Aiven)

Modes:

  Default — persist catalog to app MySQL (requires DB_* env + metakb migration).
  METAKB_E2E_LOCAL_CATALOG=1 — persist catalog to in-memory SQLite (warehouse still live).
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from sqlalchemy import Integer, create_engine, event, func, select, text
from sqlalchemy.orm import sessionmaker

from core.connection_pool import connection_pool
from metakb.constants import MetaKBSyncMode, MetaKBSyncPhase, MetaKBSyncRunStatus
from metakb.storage.catalog_repository import ensure_catalog_for_connection
from metakb.storage.reconciliation_repository import allocate_sync_generation
from metakb.storage.run_repository import (
    build_run_key,
    create_run,
    mark_run_finished,
    mark_run_running,
)
from metakb.sync.orchestrator import run_catalog_sync
from models import (
    Connection,
    MetaKBDatabase,
    MetaKBField,
    MetaKBFieldValue,
    MetaKBRelationship,
    MetaKBRelationshipColumn,
    MetaKBSyncRun,
    MetaKBTable,
    User,
)
from utils.encryption import encrypt_password

E2E_CONNECTION_ID = 900_001
LOCAL_COMPANY_CODE = "METAKB_E2E"

_SQLITE_MODELS = (
    MetaKBDatabase,
    MetaKBTable,
    MetaKBField,
    MetaKBFieldValue,
    MetaKBRelationship,
    MetaKBRelationshipColumn,
    MetaKBSyncRun,
)
_PK_COUNTER = 10_000


class LocalAsyncSession:
    """Minimal async wrapper around a synchronous SQLAlchemy session."""

    def __init__(self, sync_session):
        self.sync = sync_session

    async def execute(self, statement, *args, **kwargs):
        return self.sync.execute(statement, *args, **kwargs)

    async def flush(self):
        self.sync.flush()

    async def commit(self):
        self.sync.commit()

    async def rollback(self):
        self.sync.rollback()

    async def refresh(self, instance):
        self.sync.refresh(instance)

    async def get(self, model, ident):
        return self.sync.get(model, ident)

    def add(self, instance):
        self.sync.add(instance)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _require_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise SystemExit(f"Missing required env var: {name}")
    return value


def _warehouse_config() -> dict[str, str | int]:
    database = _require_env("METAKB_E2E_MYSQL_DATABASE")
    return {
        "host": _require_env("METAKB_E2E_MYSQL_HOST"),
        "port": int(os.getenv("METAKB_E2E_MYSQL_PORT", "3306")),
        "username": _require_env("METAKB_E2E_MYSQL_USER"),
        "password": _require_env("METAKB_E2E_MYSQL_PASSWORD"),
        "database": database,
        "schema_name": os.getenv("METAKB_E2E_MYSQL_SCHEMA", database).strip() or database,
        "connection_name": os.getenv("METAKB_E2E_CONNECTION_NAME", "MetaKB E2E Aiven").strip(),
    }


def _patch_sqlite_pk_types() -> None:
    for model in _SQLITE_MODELS:
        model.__table__.c.id.type = Integer()


def _register_sqlite_auto_ids() -> None:
    def _auto_id(_mapper, _connection, target) -> None:
        if getattr(target, "id", None) is None:
            global _PK_COUNTER
            _PK_COUNTER += 1
            target.id = _PK_COUNTER

    for model in _SQLITE_MODELS:
        event.listen(model, "before_insert", _auto_id)


def _build_local_session() -> LocalAsyncSession:
    _patch_sqlite_pk_types()
    _register_sqlite_auto_ids()
    engine = create_engine("sqlite:///:memory:", echo=False)
    for model in _SQLITE_MODELS:
        model.__table__.create(engine, checkfirst=True)
    sync_session = sessionmaker(bind=engine)()
    return LocalAsyncSession(sync_session)


def _build_connection_stub(
    *,
    host: str,
    port: int,
    database: str,
    username: str,
    password: str,
    schema_name: str,
    connection_name: str,
    company_code: str,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=E2E_CONNECTION_ID,
        type="mysql",
        connection_name=connection_name,
        host=host,
        port=port,
        database=database,
        username=username,
        encrypted_password=encrypt_password(password),
        company_code=company_code,
        schema_name=schema_name,
        ssl_mode="prefer",
        is_read_only=1,
        statement_timeout_ms=60000,
    )


async def _ensure_metakb_schema(db) -> None:
    result = await db.execute(text("SHOW TABLES LIKE 'metakb_databases'"))
    if result.first() is None:
        raise SystemExit(
            "metakb_databases table missing. Run: python scripts/run_sql_migrations.py"
        )


async def _pick_owner_user(db) -> User:
    result = await db.execute(
        select(User)
        .where(User.company_code.is_not(None))
        .order_by(User.id.asc())
        .limit(1)
    )
    user = result.scalar_one_or_none()
    if user is None:
        raise SystemExit("No user with company_code found in app database.")
    return user


async def _upsert_connection(
    db,
    *,
    owner: User,
    host: str,
    port: int,
    database: str,
    username: str,
    password: str,
    schema_name: str,
    connection_name: str,
) -> Connection:
    result = await db.execute(
        select(Connection).where(
            Connection.host == host,
            Connection.port == port,
            Connection.database == database,
            Connection.username == username,
            Connection.company_code == owner.company_code,
            Connection.is_deleted == 0,
        )
    )
    row = result.scalar_one_or_none()
    encrypted = encrypt_password(password)
    if row is None:
        row = Connection(
            type="mysql",
            connection_name=connection_name,
            host=host,
            port=port,
            database=database,
            username=username,
            encrypted_password=encrypted,
            user_id=int(owner.id),
            company_code=owner.company_code,
            visibility="personal",
            isConnected=1,
            schema_name=schema_name,
            ssl_mode="prefer",
            is_read_only=1,
            statement_timeout_ms=60000,
            health_status="healthy",
            is_deleted=0,
        )
        db.add(row)
        await db.flush()
        return row

    row.connection_name = connection_name
    row.encrypted_password = encrypted
    row.schema_name = schema_name
    row.isConnected = 1
    row.is_deleted = 0
    await db.flush()
    return row


def _connection_details(connection) -> dict:
    return {
        "type": connection.type,
        "host": connection.host,
        "port": connection.port,
        "database": connection.database,
        "username": connection.username,
        "encrypted_password": connection.encrypted_password,
        "schema_name": connection.schema_name,
        "ssl_mode": getattr(connection, "ssl_mode", None) or "prefer",
        "is_read_only": bool(
            connection.is_read_only if getattr(connection, "is_read_only", None) is not None else 1
        ),
        "statement_timeout_ms": int(getattr(connection, "statement_timeout_ms", None) or 60000),
    }


async def _analyze_counts(db, database_id: int) -> dict[str, int]:
    fingerprinted = await db.execute(
        select(func.count())
        .select_from(MetaKBField)
        .join(MetaKBTable, MetaKBTable.id == MetaKBField.table_id)
        .where(
            MetaKBTable.database_id == database_id,
            MetaKBField.active == 1,
            MetaKBField.fingerprint_status == "complete",
        )
    )
    failed = await db.execute(
        select(func.count())
        .select_from(MetaKBField)
        .join(MetaKBTable, MetaKBTable.id == MetaKBField.table_id)
        .where(
            MetaKBTable.database_id == database_id,
            MetaKBField.active == 1,
            MetaKBField.fingerprint_status == "failed",
        )
    )
    return {
        "fingerprinted": int(fingerprinted.scalar() or 0),
        "fingerprint_failed": int(failed.scalar() or 0),
    }


async def _catalog_counts(db, database_id: int) -> dict[str, int]:
    tables = await db.execute(
        select(func.count())
        .select_from(MetaKBTable)
        .where(MetaKBTable.database_id == database_id, MetaKBTable.active == 1)
    )
    fields = await db.execute(
        select(func.count())
        .select_from(MetaKBField)
        .join(MetaKBTable, MetaKBTable.id == MetaKBField.table_id)
        .where(MetaKBTable.database_id == database_id, MetaKBField.active == 1)
    )
    relationships = await db.execute(
        select(func.count())
        .select_from(MetaKBRelationship)
        .where(
            MetaKBRelationship.database_id == database_id,
            MetaKBRelationship.active == 1,
        )
    )
    return {
        "tables": int(tables.scalar() or 0),
        "fields": int(fields.scalar() or 0),
        "relationships": int(relationships.scalar() or 0),
    }


async def _sample_tables(db, database_id: int, limit: int = 5) -> list[str]:
    result = await db.execute(
        select(MetaKBTable.schema_name, MetaKBTable.name)
        .where(MetaKBTable.database_id == database_id, MetaKBTable.active == 1)
        .order_by(MetaKBTable.schema_name, MetaKBTable.name)
        .limit(limit)
    )
    return [f"{schema}.{name}" for schema, name in result.all()]


async def _run_sync(
    db,
    *,
    connection,
    company_code: str,
    catalog_mode: str,
    metadata_only: bool = False,
    full_sync: bool = False,
    eager_values: bool = False,
) -> tuple[object, object, object, dict[str, int], dict[str, int], list[str]]:
    if full_sync:
        requested_mode = MetaKBSyncMode.FULL.value
    elif metadata_only:
        requested_mode = MetaKBSyncMode.METADATA.value
    else:
        requested_mode = MetaKBSyncMode.METADATA_ANALYZE.value
    catalog = await ensure_catalog_for_connection(db, connection)
    if full_sync:
        catalog.is_full_sync = 1
    if eager_values:
        catalog.agent_eager_values = 1
    await db.flush()
    sync_generation = await allocate_sync_generation(db, catalog)
    run_key = build_run_key(
        company_code=company_code,
        connection_id=int(connection.id),
        requested_mode=requested_mode,
        generation=sync_generation,
        source="e2e:manual",
    )
    run = await create_run(
        db,
        run_key=run_key,
        database_id=int(catalog.id),
        company_code=company_code,
        connection_id=int(connection.id),
        requested_mode=requested_mode,
        generation=sync_generation,
        worker_id="e2e-script",
        lock_token="e2e",
    )
    await mark_run_running(
        db,
        run,
        current_phase=MetaKBSyncPhase.METADATA.value,
        worker_id="e2e-script",
        lock_token="e2e",
        now=_utcnow(),
    )
    await db.commit()

    await connection_pool.close_connection(int(connection.id))
    established = await connection_pool.establish_connection(
        int(connection.id),
        _connection_details(connection),
    )
    if not established:
        raise SystemExit("Could not establish warehouse pool for connection")

    pool_info = connection_pool.pools.get(int(connection.id))
    if pool_info is None:
        raise SystemExit("Warehouse pool missing after establish_connection")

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
    if result.succeeded:
        await mark_run_finished(
            db,
            run,
            status=MetaKBSyncRunStatus.SUCCEEDED.value,
            finished_at=_utcnow(),
            counters=result.counters,
        )
    else:
        status = (
            MetaKBSyncRunStatus.PARTIAL.value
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
    analyze_counts = (
        await _analyze_counts(db, int(catalog.id))
        if result.analyze_ran
        else {"fingerprinted": 0, "fingerprint_failed": 0}
    )
    samples = await _sample_tables(db, int(catalog.id))
    await db.refresh(catalog)
    await db.refresh(run)
    await connection_pool.close_connection(int(connection.id))
    return catalog, run, result, counts, analyze_counts, samples


def _print_summary(
    *,
    catalog_mode: str,
    connection,
    company_code: str,
    catalog,
    run,
    result,
    counts: dict[str, int],
    analyze_counts: dict[str, int],
    samples: list[str],
) -> None:
    print("=== MetaKB E2E catalog sync ===")
    print(f"catalog_mode: {catalog_mode}")
    print(f"requested_mode: {run.requested_mode}")
    print(f"connection_id: {connection.id}")
    print(f"catalog_id: {catalog.id}")
    print(f"company_code: {company_code}")
    print(f"generation: {catalog.current_generation}")
    print(f"sync_succeeded: {result.succeeded}")
    print(f"sync_partial: {result.partial}")
    print(f"analyze_ran: {result.analyze_ran}")
    print(f"sensitivity_ran: {getattr(result, 'sensitivity_ran', False)}")
    print(f"field_values_ran: {getattr(result, 'field_values_ran', False)}")
    print(f"error_code: {result.error_code}")
    print(f"error_safe: {result.error_safe}")
    print(f"initial_sync_status: {catalog.initial_sync_status}")
    print(f"completed_generation: {catalog.completed_generation}")
    print(f"last_analyze_at: {catalog.last_analyze_at}")
    print(
        "catalog_counts: "
        f"tables={counts['tables']} fields={counts['fields']} relationships={counts['relationships']}"
    )
    if result.analyze_ran:
        print(
            "analyze_counts: "
            f"fingerprinted={analyze_counts['fingerprinted']} "
            f"fingerprint_failed={analyze_counts['fingerprint_failed']}"
        )
    print(f"sample_tables: {', '.join(samples)}")
    print(f"run_status: {run.status}")
    if result.counters:
        print(f"counters: {result.counters}")


async def _run_with_app_db(
    cfg: dict[str, str | int],
    *,
    metadata_only: bool,
    full_sync: bool,
    eager_values: bool,
) -> int:
    from config.database import db_manager

    await db_manager.initialize_connection()
    async with db_manager.SessionLocal() as db:
        await _ensure_metakb_schema(db)
        owner = await _pick_owner_user(db)
        connection = await _upsert_connection(
            db,
            owner=owner,
            host=str(cfg["host"]),
            port=int(cfg["port"]),
            database=str(cfg["database"]),
            username=str(cfg["username"]),
            password=str(cfg["password"]),
            schema_name=str(cfg["schema_name"]),
            connection_name=str(cfg["connection_name"]),
        )
        catalog, run, result, counts, analyze_counts, samples = await _run_sync(
            db,
            connection=connection,
            company_code=str(owner.company_code),
            catalog_mode="app_mysql",
            metadata_only=metadata_only,
            full_sync=full_sync,
            eager_values=eager_values,
        )
        _print_summary(
            catalog_mode="app_mysql",
            connection=connection,
            company_code=str(owner.company_code),
            catalog=catalog,
            run=run,
            result=result,
            counts=counts,
            analyze_counts=analyze_counts,
            samples=samples,
        )
    return 0 if result.succeeded else 1


async def _run_with_local_catalog(
    cfg: dict[str, str | int],
    *,
    metadata_only: bool,
    full_sync: bool,
    eager_values: bool,
) -> int:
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
    catalog, run, result, counts, analyze_counts, samples = await _run_sync(
        db,
        connection=connection,
        company_code=LOCAL_COMPANY_CODE,
        catalog_mode="local_sqlite",
        metadata_only=metadata_only,
        full_sync=full_sync,
        eager_values=eager_values,
    )
    _print_summary(
        catalog_mode="local_sqlite",
        connection=connection,
        company_code=LOCAL_COMPANY_CODE,
        catalog=catalog,
        run=run,
        result=result,
        counts=counts,
        analyze_counts=analyze_counts,
        samples=samples,
    )
    return 0 if result.succeeded else 1


async def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run MetaKB catalog sync E2E test (metadata + analyze by default)"
    )
    parser.add_argument(
        "--local-catalog",
        action="store_true",
        help="Persist catalog to in-memory SQLite instead of app MySQL",
    )
    parser.add_argument(
        "--metadata-only",
        action="store_true",
        help="Run metadata reconciliation only (skip analyze phase)",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="Run full sync (metadata + analyze + sensitivity + FieldValues)",
    )
    parser.add_argument(
        "--eager-values",
        action="store_true",
        help="Enable agent_eager_values on the catalog for full sync FieldValues creation",
    )
    args = parser.parse_args()
    local_catalog = args.local_catalog or os.getenv("METAKB_E2E_LOCAL_CATALOG", "").strip() in {
        "1",
        "true",
        "yes",
    }
    cfg = _warehouse_config()
    if local_catalog:
        return await _run_with_local_catalog(
            cfg,
            metadata_only=args.metadata_only,
            full_sync=args.full,
            eager_values=args.eager_values,
        )
    return await _run_with_app_db(
        cfg,
        metadata_only=args.metadata_only,
        full_sync=args.full,
        eager_values=args.eager_values,
    )


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
