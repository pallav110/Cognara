from datetime import timedelta
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

from knowledge_base.governance.capability_service import (
    CapabilityProfileRequiredError,
    _persist_profile,
    _probe_mongodb_pool,
    _probe_relational_pool,
    connection_config_fingerprint,
    require_fresh_ready_profile,
    run_connection_preflight,
)
from knowledge_base.governance.utils import utcnow
from knowledge_base.hitl.schemas import Stage0CapabilityProfile
from models import Connection, User
from routers.kb_creator import create_governed_kb_run, verify_kb_connection_preflight


def _connection(**changes):
    values = {
        "id": 7,
        "company_code": "COMP",
        "user_id": 11,
        "type": "mysql",
        "host": "db.internal.example",
        "port": 3306,
        "database": "analytics",
        "username": "reader",
        "encrypted_password": "encrypted-secret",
        "schema_name": None,
        "ssl_mode": "prefer",
        "is_read_only": 1,
        "statement_timeout_ms": 30000,
    }
    values.update(changes)
    return Connection(**values)


def _profile(connection=None, **changes):
    connection = connection or _connection()
    now = utcnow()
    values = {
        "profile_id": "cap_test",
        "company_code": "COMP",
        "connection_id": connection.id,
        "created_by": 11,
        "verified_at": now,
        "expires_at": now + timedelta(minutes=15),
        "connection_config_fingerprint": connection_config_fingerprint(connection),
        "status": "ready",
        "dialect": "mysql",
        "server_version": "10.11.6-MariaDB",
        "read_only_verified": True,
        "supports_source_comments": True,
        "supports_statement_timeout": True,
        "timeout_strategy": "connector_capability",
        "metadata_access": {"tables": True, "columns": True, "keys": True, "comments": True},
        "connection_health": "ready",
        "probe_details": {
            "reachability": "passed",
            "read_only": "passed",
            "metadata": "passed",
            "timeout": "passed",
        },
    }
    values.update(changes)
    return Stage0CapabilityProfile.model_validate(values)


class _Result:
    def __init__(self, *, scalar=None, first=object()):
        self._scalar = scalar
        self._first = first

    def scalar(self):
        return self._scalar

    def first(self):
        return self._first


class _ConnectionContext:
    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self.connection

    def __exit__(self, *_args):
        return False


def test_mariadb_preflight_uses_supported_timeout_variable_and_read_only_session():
    statements = []

    class FakeSourceConnection:
        def execute(self, statement, _params=None):
            sql = str(statement)
            statements.append(sql)
            if "SELECT VERSION" in sql:
                return _Result(scalar="10.11.6-MariaDB")
            if "transaction_read_only" in sql:
                raise RuntimeError("unknown variable")
            if "tx_read_only" in sql:
                return _Result(scalar=1)
            return _Result()

    pool = MagicMock()
    pool.connect.return_value = _ConnectionContext(FakeSourceConnection())

    result = _probe_relational_pool(
        _connection(), {"type": "mysql", "pool": pool}
    )

    assert result["read_only_verified"] is True
    assert all(result["metadata_access"].values())
    assert result["supports_statement_timeout"] is True
    assert any("max_statement_time" in sql for sql in statements)
    assert not any("max_execution_time" in sql for sql in statements)


def test_postgres_preflight_measures_read_only_metadata_comments_and_timeout():
    statements = []

    class FakeSourceConnection:
        def execute(self, statement, _params=None):
            sql = str(statement)
            statements.append(sql)
            if "server_version" in sql:
                return _Result(scalar="16.3")
            if "transaction_read_only" in sql:
                return _Result(scalar="on")
            return _Result()

    pool = MagicMock()
    pool.connect.return_value = _ConnectionContext(FakeSourceConnection())

    result = _probe_relational_pool(
        _connection(type="postgresql", port=5432, database="warehouse"),
        {"type": "postgresql", "pool": pool},
    )

    assert result["read_only_verified"] is True
    assert result["supports_source_comments"] is True
    assert result["supports_statement_timeout"] is True
    assert any("pg_catalog.obj_description" in sql for sql in statements)
    assert any("SET statement_timeout" in sql for sql in statements)


def test_mongodb_preflight_measures_ping_collections_and_read_only_flag():
    class FakeCollection:
        def __init__(self, docs):
            self._docs = docs

        def find_one(self, projection=None):
            return self._docs[0] if self._docs else None

        def estimated_document_count(self):
            return len(self._docs)

    class FakeDatabase:
        def __init__(self):
            self._collections = {"users": FakeCollection([{"_id": 1}])}

        def list_collection_names(self):
            return list(self._collections.keys())

        def __getitem__(self, name):
            return self._collections[name]

    class FakeMongoClient:
        def __init__(self):
            self._db = FakeDatabase()
            self.admin = self

        def command(self, name):
            if name == "ping":
                return {"ok": 1}
            if name == "buildInfo":
                return {"version": "7.0.12"}
            raise ValueError(name)

        def __getitem__(self, database_name):
            assert database_name == "proactive_pilot"
            return self._db

    result = _probe_mongodb_pool(
        _connection(type="mongodb", port=27018, database="proactive_pilot"),
        {"type": "mongodb", "pool": FakeMongoClient()},
    )

    assert result["server_version"] == "7.0.12"
    assert result["read_only_verified"] is True
    assert result["metadata_access"]["tables"] is True
    assert result["metadata_access"]["columns"] is True
    assert result["metadata_access"]["keys"] is False
    assert result["supports_statement_timeout"] is False


@pytest.mark.asyncio
async def test_preflight_stops_before_source_when_read_only_not_configured():
    connection = _connection(is_read_only=0)

    async def persist(_db, **kwargs):
        return Stage0CapabilityProfile.model_validate(kwargs["profile_values"])

    with (
        patch(
            "knowledge_base.governance.capability_service._persist_profile",
            new=AsyncMock(side_effect=persist),
        ),
        patch(
            "knowledge_base.governance.capability_service.connection_pool.establish_connection",
            new=AsyncMock(),
        ) as establish,
    ):
        profile = await run_connection_preflight(
            AsyncMock(),
            connection=connection,
            current_user=User(id=11, company_id="COMP"),
            company_code="COMP",
        )

    assert profile.status == "blocking"
    assert profile.blocking_reason == "read_only_not_configured"
    establish.assert_not_awaited()


@pytest.mark.asyncio
async def test_successful_preflight_measures_refreshes_and_persists_ready_profile():
    connection = _connection()
    db = AsyncMock()
    db.get.return_value = User(id=11, company_id="COMP")
    measured = {
        "server_version": "8.0.39",
        "read_only_verified": True,
        "supports_source_comments": True,
        "supports_statement_timeout": False,
        "metadata_access": {"tables": True, "columns": True, "keys": True, "comments": True},
    }

    async def persist(_db, **kwargs):
        return Stage0CapabilityProfile.model_validate(kwargs["profile_values"])

    fake_pool = {"type": "mysql", "pool": MagicMock()}
    with (
        patch.dict(
            "knowledge_base.governance.capability_service.connection_pool.pools",
            {connection.id: fake_pool},
            clear=True,
        ),
        patch(
            "knowledge_base.governance.capability_service.connection_pool.establish_connection",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "knowledge_base.governance.capability_service.connection_pool.close_connection",
            new=AsyncMock(),
        ) as close,
        patch(
            "knowledge_base.governance.capability_service.asyncio.to_thread",
            new=AsyncMock(return_value=measured),
        ),
        patch(
            "services.connection_metadata_service.ensure_connection_table_metadata",
            new=AsyncMock(return_value={
                "tables": [{"table_name": "orders", "schema_info": {"columns": [{"name": "id"}]}}]
            }),
        ) as metadata,
        patch(
            "knowledge_base.governance.capability_service._persist_profile",
            new=AsyncMock(side_effect=persist),
        ),
    ):
        profile = await run_connection_preflight(
            db,
            connection=connection,
            current_user=User(id=11, company_id="COMP"),
            company_code="COMP",
        )

    assert profile.status == "ready"
    assert profile.timeout_strategy == "application_timeout"
    assert profile.probe_details.timeout == "fallback"
    close.assert_awaited_once_with(connection.id)
    metadata.assert_awaited_once()


@pytest.mark.asyncio
async def test_file_preflight_parses_metadata_and_allows_no_relational_keys():
    connection = _connection(
        type="excel",
        host="https://files.example.test/quarterly-sales.csv",
        port=0,
        database="quarterly-sales.csv",
    )

    async def persist(_db, **kwargs):
        return Stage0CapabilityProfile.model_validate(kwargs["profile_values"])

    with (
        patch(
            "services.connection_metadata_service.refresh_connection_table_metadata_from_source",
            new=AsyncMock(return_value={
                "tables": [{
                    "table_name": "quarterly_sales",
                    "description": "Quarterly sales export",
                    "schema_info": {"columns": [{"name": "amount"}]},
                }],
            }),
        ) as refresh,
        patch(
            "services.duckdb_source_executor.source_from_connection",
            return_value={"type": "excel", "file_path": "https://files.example.test/quarterly-sales.csv"},
        ),
        patch(
            "knowledge_base.governance.capability_service.asyncio.to_thread",
            new=AsyncMock(return_value=[{"source_readable": 1}]),
        ) as source_read,
        patch(
            "knowledge_base.governance.capability_service._persist_profile",
            new=AsyncMock(side_effect=persist),
        ),
        patch(
            "knowledge_base.governance.capability_service.connection_pool.establish_connection",
            new=AsyncMock(),
        ) as establish,
    ):
        profile = await run_connection_preflight(
            AsyncMock(),
            connection=connection,
            current_user=User(id=11, company_id="COMP"),
            company_code="COMP",
        )

    assert profile.status == "ready"
    assert profile.dialect == "duckdb"
    assert profile.metadata_access.tables is True
    assert profile.metadata_access.columns is True
    assert profile.metadata_access.keys is False
    assert profile.read_only_verified is True
    assert profile.timeout_strategy == "application_timeout"
    refresh.assert_awaited_once()
    source_read.assert_awaited_once()
    establish.assert_not_awaited()


@pytest.mark.asyncio
async def test_file_profile_is_accepted_without_fictitious_key_metadata():
    connection = _connection(type="gsheet", host="https://docs.google.com/spreadsheets/d/test", port=0)
    profile = _profile(
        connection,
        dialect="duckdb",
        supports_statement_timeout=False,
        timeout_strategy="application_timeout",
        metadata_access={"tables": True, "columns": True, "keys": False, "comments": False},
    )
    with patch(
        "knowledge_base.governance.capability_service.load_latest_profile",
        new=AsyncMock(return_value=(MagicMock(), profile)),
    ):
        accepted = await require_fresh_ready_profile(
            AsyncMock(), company_code="COMP", connection=connection
        )

    assert accepted.profile_id == profile.profile_id


@pytest.mark.asyncio
async def test_governed_worker_builds_bounded_duckdb_executor_for_file_source():
    from services.agent_connection_utils import build_db_executor

    connection = _connection(type="excel", host="/tmp/quarterly-sales.csv", port=0)
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = connection
    db.execute.return_value = result

    with (
        patch(
            "services.duckdb_source_executor.source_from_connection",
            return_value={"type": "excel", "file_path": "/tmp/quarterly-sales.csv"},
        ),
        patch(
            "services.duckdb_source_executor.execute_query",
            return_value=[{"amount": 42}],
        ) as execute_query,
    ):
        executor = await build_db_executor(db=db, connection_id=connection.id)
        rows = executor("SELECT amount FROM quarterly_sales")

    assert rows == [{"amount": 42}]
    assert executor._kb_max_concurrency == 1
    execute_query.assert_called_once_with(
        "SELECT amount FROM quarterly_sales",
        {"type": "excel", "file_path": "/tmp/quarterly-sales.csv"},
        timeout_seconds=30,
    )


@pytest.mark.asyncio
async def test_source_probe_failure_is_blocking_and_does_not_persist_raw_credentials():
    connection = _connection()

    async def persist(_db, **kwargs):
        return Stage0CapabilityProfile.model_validate(kwargs["profile_values"])

    with (
        patch.dict(
            "knowledge_base.governance.capability_service.connection_pool.pools",
            {connection.id: {"type": "mysql", "pool": MagicMock()}},
            clear=True,
        ),
        patch(
            "knowledge_base.governance.capability_service.connection_pool.close_connection",
            new=AsyncMock(),
        ),
        patch(
            "knowledge_base.governance.capability_service.connection_pool.establish_connection",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "knowledge_base.governance.capability_service.asyncio.to_thread",
            new=AsyncMock(side_effect=RuntimeError("access denied password=raw-secret")),
        ),
        patch(
            "knowledge_base.governance.capability_service._persist_profile",
            new=AsyncMock(side_effect=persist),
        ),
    ):
        db = AsyncMock()
        db.get.return_value = User(id=11, company_id="COMP")
        profile = await run_connection_preflight(
            db,
            connection=connection,
            current_user=User(id=11, company_id="COMP"),
            company_code="COMP",
        )

    assert profile.status == "blocking"
    assert profile.blocking_reason == "source_preflight_failed"
    assert profile.probe_details.reachability == "failed"
    assert "raw-secret" not in (profile.diagnostic or "")


@pytest.mark.asyncio
async def test_metadata_refresh_failure_is_recorded_after_successful_source_probe():
    connection = _connection()
    measured = _profile(connection).model_dump()["metadata_access"]
    probe_result = {
        "server_version": "8.0.39",
        "read_only_verified": True,
        "supports_source_comments": True,
        "supports_statement_timeout": True,
        "metadata_access": measured,
    }

    async def persist(_db, **kwargs):
        return Stage0CapabilityProfile.model_validate(kwargs["profile_values"])

    with (
        patch.dict(
            "knowledge_base.governance.capability_service.connection_pool.pools",
            {connection.id: {"type": "mysql", "pool": MagicMock()}},
            clear=True,
        ),
        patch(
            "knowledge_base.governance.capability_service.connection_pool.close_connection",
            new=AsyncMock(),
        ),
        patch(
            "knowledge_base.governance.capability_service.connection_pool.establish_connection",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "knowledge_base.governance.capability_service.asyncio.to_thread",
            new=AsyncMock(return_value=probe_result),
        ),
        patch(
            "services.connection_metadata_service.ensure_connection_table_metadata",
            new=AsyncMock(side_effect=RuntimeError("permission denied for schema private")),
        ),
        patch(
            "knowledge_base.governance.capability_service._persist_profile",
            new=AsyncMock(side_effect=persist),
        ),
    ):
        db = AsyncMock()
        db.get.return_value = User(id=11, company_id="COMP")
        profile = await run_connection_preflight(
            db,
            connection=connection,
            current_user=User(id=11, company_id="COMP"),
            company_code="COMP",
        )

    assert profile.status == "blocking"
    assert profile.blocking_reason == "metadata_access_unavailable"
    assert profile.probe_details.reachability == "passed"
    assert profile.probe_details.read_only == "passed"
    assert profile.probe_details.metadata == "failed"


@pytest.mark.asyncio
async def test_persisted_profile_is_secret_free_and_immutable_row_is_inserted():
    connection = _connection()
    profile = _profile(connection)
    locked_result = MagicMock()
    locked_result.scalar_one.return_value = connection
    db = AsyncMock()
    db.execute.return_value = locked_result
    db.add = MagicMock()

    saved = await _persist_profile(
        db,
        connection_id=connection.id,
        expected_fingerprint=connection_config_fingerprint(connection),
        profile_values=profile.model_dump(mode="json"),
    )

    row = db.add.call_args.args[0]
    assert saved.status == "ready"
    assert "encrypted-secret" not in row.profile_json
    assert "db.internal.example" not in row.profile_json
    assert "reader" not in row.profile_json
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_stage1_rejects_missing_stale_blocking_or_changed_profiles():
    connection = _connection()
    db = AsyncMock()

    with patch(
        "knowledge_base.governance.capability_service.load_latest_profile",
        new=AsyncMock(return_value=None),
    ):
        with pytest.raises(CapabilityProfileRequiredError, match="preflight_required"):
            await require_fresh_ready_profile(db, company_code="COMP", connection=connection)

    stale = _profile(connection, expires_at=utcnow() - timedelta(seconds=1))
    with patch(
        "knowledge_base.governance.capability_service.load_latest_profile",
        new=AsyncMock(return_value=(MagicMock(), stale)),
    ):
        with pytest.raises(CapabilityProfileRequiredError, match="preflight_stale"):
            await require_fresh_ready_profile(db, company_code="COMP", connection=connection)

    blocked = _profile(
        connection,
        status="blocking",
        blocking_reason="metadata_access_unavailable",
        connection_health="blocking",
    )
    with patch(
        "knowledge_base.governance.capability_service.load_latest_profile",
        new=AsyncMock(return_value=(MagicMock(), blocked)),
    ):
        with pytest.raises(CapabilityProfileRequiredError, match="metadata_access_unavailable"):
            await require_fresh_ready_profile(db, company_code="COMP", connection=connection)

    changed = _profile(connection)
    connection.database = "changed_after_preflight"
    with patch(
        "knowledge_base.governance.capability_service.load_latest_profile",
        new=AsyncMock(return_value=(MagicMock(), changed)),
    ):
        with pytest.raises(CapabilityProfileRequiredError, match="preflight_stale_connection_changed"):
            await require_fresh_ready_profile(db, company_code="COMP", connection=connection)


def test_unknown_stage0_profile_version_fails_closed():
    payload = _profile().model_dump(mode="json")
    payload["profile_version"] = 2
    with pytest.raises(ValidationError):
        Stage0CapabilityProfile.model_validate(payload)


@pytest.mark.asyncio
async def test_preflight_endpoint_returns_user_facing_verified_message(caplog):
    caplog.set_level(logging.INFO)
    connection = _connection()
    profile = _profile(connection)
    with (
        patch(
            "routers.kb_creator._require_connection_access",
            new=AsyncMock(return_value=connection),
        ),
        patch(
            "knowledge_base.governance.capability_service.run_connection_preflight",
            new=AsyncMock(return_value=profile),
        ) as preflight,
    ):
        response = await verify_kb_connection_preflight(
            connection_id=7,
            current_user=User(id=11, company_id="COMP"),
            db=AsyncMock(),
        )

    assert response["status"] == "ready"
    assert response["ready"] is True
    assert response["message"] == "Connection verified and ready for knowledge-base runs."
    assert response["is_stale"] is False
    assert "KB_PREFLIGHT_API_REQUEST connection_id=7" in caplog.text
    assert "KB_PREFLIGHT_API_RESULT connection_id=7 ready=True status=ready" in caplog.text
    preflight.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_run_stops_before_reads_when_preflight_is_missing():
    connection = _connection()
    db = AsyncMock()
    locked_connection_result = MagicMock()
    locked_connection_result.scalar_one.return_value = connection
    db.execute.return_value = locked_connection_result
    with (
        patch(
            "routers.kb_creator._require_connection_access",
            new=AsyncMock(return_value=connection),
        ),
        patch(
            "knowledge_base.governance.capability_service.require_fresh_ready_profile",
            new=AsyncMock(side_effect=CapabilityProfileRequiredError("preflight_required")),
        ),
        patch(
            "knowledge_base.governance.run_service.create_run",
            new=AsyncMock(),
        ) as create_run,
    ):
        with pytest.raises(Exception) as exc_info:
            await create_governed_kb_run(
                connection_id=7,
                payload=None,
                current_user=User(id=11, company_id="COMP"),
                db=db,
            )

    assert getattr(exc_info.value, "status_code", None) == 409
    assert exc_info.value.detail["code"] == "preflight_required"
    assert exc_info.value.detail["connection_id"] == 7
    assert exc_info.value.detail["ready"] is False
    assert exc_info.value.detail["reason"] == "preflight_required"
    assert exc_info.value.detail["blocking_reason"] == "preflight_required"
    assert exc_info.value.detail["preflight_endpoint"] == "/kb/connections/7/preflight"
    assert db.execute.await_count == 1  # connection-row lock only; no metadata reads
    create_run.assert_not_awaited()
