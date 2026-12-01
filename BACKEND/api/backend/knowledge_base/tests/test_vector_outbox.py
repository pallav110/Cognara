"""
Unit tests for Task 5: Async Vector Outbox Worker.

Tests:
1. claim_outbox_batch locks pending rows and updates status to 'in_progress'.
2. process_outbox_row handles 'upsert' and 'delete' operations using deterministic point IDs.
3. mark_outbox_complete updates status to 'completed'.
4. mark_outbox_retry updates status to 'pending' on transient failures and 'failed' on reaching max attempts.
5. drain_vector_outbox processes batches sequentially.
6. Qdrant failure resilience and idempotent retries.
"""

import json
import logging
from datetime import datetime, timedelta, timezone
import pytest
from unittest.mock import AsyncMock, patch
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from models import Base, KBVectorOutbox, KBKnowledgeEntity, KBVectorIndexRun
from knowledge_base.governance.constants import VectorOutboxStatus
from knowledge_base.governance.vector_outbox_worker import (
    classify_embedding_provider_error,
    claim_outbox_batch,
    derive_point_id,
    drain_vector_outbox,
    mark_outbox_complete,
    mark_outbox_retry,
    process_outbox_row,
    reset_retryable_outbox_rows,
    update_vector_index_run_checkpoint,
)


_pk_counter = 8000
_run_pk_counter = 9000


def _register_auto_id_listeners():
    @event.listens_for(KBVectorOutbox, "before_insert")
    def _auto_id(mapper, connection, target):
        global _pk_counter
        if getattr(target, "id", None) is None:
            _pk_counter += 1
            target.id = _pk_counter

    @event.listens_for(KBVectorIndexRun, "before_insert")
    def _auto_id_for_run(mapper, connection, target):
        global _run_pk_counter
        if getattr(target, "id", None) is None:
            _run_pk_counter += 1
            target.id = _run_pk_counter


_register_auto_id_listeners()


def test_embedding_billing_error_is_provider_blocked_with_long_retry():
    blocked, retry_seconds = classify_embedding_provider_error(
        RuntimeError("429 RESOURCE_EXHAUSTED: prepayment credits are depleted")
    )
    assert blocked is True
    assert retry_seconds == 900


def test_non_provider_error_is_not_provider_blocked():
    blocked, retry_seconds = classify_embedding_provider_error(
        RuntimeError("Qdrant collection schema mismatch")
    )
    assert blocked is False
    assert retry_seconds == 0


def test_embedding_service_unavailable_is_provider_blocked():
    blocked, retry_seconds = classify_embedding_provider_error(
        RuntimeError("503 UNAVAILABLE: The service is currently unavailable")
    )
    assert blocked is True
    assert retry_seconds == 60


class MockAsyncSession:
    def __init__(self, sync_session):
        self.sync = sync_session

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        pass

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

    def add(self, instance):
        self.sync.add(instance)

    def add_all(self, instances):
        self.sync.add_all(instances)


@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:", echo=False)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    mock_async = MockAsyncSession(session)
    yield mock_async
    session.close()


def _create_outbox_row(
    session,
    *,
    company_code: str = "COMP01",
    connection_id: int = 1,
    run_id: str = "run_test_01",
    record_key: str = "entity:table:sales_order",
    record_version: int = 1,
    operation: str = "upsert",
    idempotency_key: str = "idem_01",
    payload: dict = None,
    status: str = "pending",
) -> KBVectorOutbox:
    p = payload or {
        "company_code": company_code,
        "connection_id": connection_id,
        "run_id": run_id,
        "record_key": record_key,
        "record_version": record_version,
        "operation": operation,
        "vector_text": f"entity table: {record_key}",
        "metadata": {"record_kind": "entity"},
    }
    row = KBVectorOutbox(
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_key=record_key,
        record_version=record_version,
        operation=operation,
        idempotency_key=idempotency_key,
        payload_json=json.dumps(p),
        status=status,
        attempts=0,
    )
    session.add(row)
    session.sync.flush()
    return row


@pytest.mark.asyncio
async def test_derive_point_id():
    pid1 = derive_point_id("COMP01", 1, "entity:table:orders")
    pid2 = derive_point_id("COMP01", 1, "entity:table:orders")
    pid3 = derive_point_id("COMP01", 1, "entity:table:customers")

    assert pid1 == pid2
    assert pid1 != pid3
    assert len(pid1) == 36  # standard UUID format string


@pytest.mark.asyncio
async def test_claim_outbox_batch(db_session):
    _create_outbox_row(db_session, idempotency_key="k1", status="pending")
    _create_outbox_row(db_session, idempotency_key="k2", status="pending")
    _create_outbox_row(db_session, idempotency_key="k3", status="completed")

    claimed = await claim_outbox_batch(db_session, limit=10)
    assert len(claimed) == 2
    for row in claimed:
        assert row.status == VectorOutboxStatus.IN_PROGRESS.value
        assert row.attempts == 1
        assert row.locked_at is not None


@pytest.mark.asyncio
async def test_claim_outbox_batch_handles_naive_retry_datetime(db_session):
    row = _create_outbox_row(db_session, idempotency_key="k_retry", status="pending")
    row.attempts = 1
    row.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    await db_session.flush()

    claimed = await claim_outbox_batch(db_session, limit=10)

    assert claimed == []
    assert row.status == VectorOutboxStatus.PENDING.value


@pytest.mark.asyncio
async def test_mark_outbox_complete(db_session):
    row = _create_outbox_row(db_session, idempotency_key="k1", status="in_progress")
    await mark_outbox_complete(db_session, row.id)

    assert row.status == VectorOutboxStatus.COMPLETED.value
    assert row.processed_at is not None
    assert row.last_error_json is None


@pytest.mark.asyncio
async def test_mark_outbox_retry_transient(db_session):
    row = _create_outbox_row(db_session, idempotency_key="k1", status="in_progress")
    row.attempts = 1

    err = {"error_class": "QdrantTimeout", "error_message": "Connection timed out"}
    await mark_outbox_retry(db_session, row.id, err, max_attempts=5)

    assert row.status == VectorOutboxStatus.PENDING.value
    assert "QdrantTimeout" in row.last_error_json


@pytest.mark.asyncio
async def test_mark_outbox_retry_max_attempts_reached(db_session):
    row = _create_outbox_row(db_session, idempotency_key="k1", status="in_progress")
    row.attempts = 5

    err = {"error_class": "QdrantTimeout", "error_message": "Connection timed out"}
    await mark_outbox_retry(db_session, row.id, err, max_attempts=5)

    assert row.status == VectorOutboxStatus.FAILED.value
    assert "QdrantTimeout" in row.last_error_json


@pytest.mark.asyncio
async def test_process_outbox_row_upsert(db_session):
    row = _create_outbox_row(db_session, operation="upsert", idempotency_key="k1")

    mock_qdrant = AsyncMock()
    mock_qdrant.upsert = AsyncMock()

    with patch("knowledge_base.governance.vector_outbox_worker.get_qdrant_client_async", return_value=mock_qdrant), \
         patch("knowledge_base.governance.vector_outbox_worker.init_kb_collection", new_callable=AsyncMock), \
         patch("knowledge_base.governance.vector_outbox_worker.get_gemini_embeddings", return_value=[[0.1] * 768]):
        await process_outbox_row(row)

    mock_qdrant.upsert.assert_called_once()
    call_kwargs = mock_qdrant.upsert.call_args.kwargs
    assert call_kwargs["collection_name"] == "knowledge_base_COMP01_1"
    points = call_kwargs["points"]
    assert len(points) == 1
    assert points[0].id == derive_point_id("COMP01", 1, "entity:table:sales_order", row.record_version)


@pytest.mark.asyncio
async def test_process_outbox_row_delete(db_session):
    row = _create_outbox_row(db_session, operation="delete", idempotency_key="k1")

    mock_qdrant = AsyncMock()
    mock_qdrant.collection_exists.return_value = True
    mock_qdrant.delete = AsyncMock()

    with patch("knowledge_base.governance.vector_outbox_worker.get_qdrant_client_async", return_value=mock_qdrant):
        await process_outbox_row(row)

    mock_qdrant.delete.assert_called_once()
    call_kwargs = mock_qdrant.delete.call_args.kwargs
    assert call_kwargs["collection_name"] == "knowledge_base_COMP01_1"


@pytest.mark.asyncio
async def test_drain_vector_outbox_full_flow(db_session):
    _create_outbox_row(db_session, record_key="key1", idempotency_key="k1")
    _create_outbox_row(db_session, record_key="key2", idempotency_key="k2")

    mock_qdrant = AsyncMock()
    mock_qdrant.upsert = AsyncMock()
    mock_init_collection = AsyncMock()

    with patch("config.database.db_manager.SessionLocal", return_value=db_session), \
         patch("knowledge_base.governance.vector_outbox_worker.get_qdrant_client_async", return_value=mock_qdrant), \
         patch("knowledge_base.governance.vector_outbox_worker.init_kb_collection", mock_init_collection), \
         patch("knowledge_base.governance.vector_outbox_worker.get_gemini_embeddings", return_value=[[0.1] * 768]):
        res = await drain_vector_outbox(batch_size=10, max_batches=1)

    assert res["status"] == "success"
    assert res["claimed"] == 2
    assert res["completed"] == 2
    assert res["failed"] == 0
    assert mock_init_collection.await_count == 1


@pytest.mark.asyncio
async def test_embedding_billing_outage_pauses_rows_without_permanent_failure(db_session):
    row = _create_outbox_row(
        db_session,
        record_key="billing-key",
        idempotency_key="billing-failure",
    )
    row.attempts = 4
    row.next_attempt_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    await db_session.flush()

    mock_qdrant = AsyncMock()
    with patch("config.database.db_manager.SessionLocal", return_value=db_session), \
         patch("knowledge_base.governance.vector_outbox_worker.get_qdrant_client_async", return_value=mock_qdrant), \
         patch("knowledge_base.governance.vector_outbox_worker.init_kb_collection", new_callable=AsyncMock), \
         patch(
             "knowledge_base.governance.vector_outbox_worker.get_gemini_embeddings",
             side_effect=RuntimeError("429 RESOURCE_EXHAUSTED: prepayment credits are depleted"),
         ):
        result = await drain_vector_outbox(batch_size=10, max_batches=1, max_attempts=5)

    refreshed = (
        await db_session.execute(select(KBVectorOutbox).where(KBVectorOutbox.id == row.id))
    ).scalar_one()
    checkpoint = (
        await db_session.execute(
            select(KBVectorIndexRun).where(KBVectorIndexRun.run_id == row.run_id)
        )
    ).scalar_one()

    assert result["failed"] == 0
    assert result["retried"] == 1
    assert refreshed.status == VectorOutboxStatus.PENDING.value
    assert refreshed.next_attempt_at is not None
    assert "embedding_provider_blocked" in refreshed.last_error_json
    assert checkpoint.phase == "provider_blocked"
    assert checkpoint.status == "provider_blocked"
    assert checkpoint.completed_at is not None


@pytest.mark.asyncio
async def test_qdrant_503_is_degraded_not_embedding_provider_blocked(db_session, caplog):
    caplog.set_level(logging.INFO)
    row = _create_outbox_row(
        db_session,
        record_key="qdrant-key",
        idempotency_key="qdrant-503",
    )
    await db_session.flush()

    mock_qdrant = AsyncMock()
    mock_qdrant.upsert.side_effect = RuntimeError("503 service unavailable from Qdrant")
    with patch("config.database.db_manager.SessionLocal", return_value=db_session), \
         patch("knowledge_base.governance.vector_outbox_worker.get_qdrant_client_async", return_value=mock_qdrant), \
         patch("knowledge_base.governance.vector_outbox_worker.init_kb_collection", new_callable=AsyncMock), \
         patch("knowledge_base.governance.vector_outbox_worker.get_gemini_embeddings", return_value=[[0.1] * 768]):
        result = await drain_vector_outbox(batch_size=10, max_batches=1, max_attempts=5)

    refreshed = (
        await db_session.execute(select(KBVectorOutbox).where(KBVectorOutbox.id == row.id))
    ).scalar_one()
    checkpoint = (
        await db_session.execute(
            select(KBVectorIndexRun).where(KBVectorIndexRun.run_id == row.run_id)
        )
    ).scalar_one()

    assert result["retried"] == 1
    assert "embedding_provider_blocked" not in refreshed.last_error_json
    assert json.loads(refreshed.last_error_json)["failure_phase"] == "qdrant_upsert"
    assert checkpoint.phase == "vector_degraded"
    assert checkpoint.status == "vector_degraded"
    assert "failure_phase=qdrant_upsert" in caplog.text
    assert "provider_blocked=False" in caplog.text


@pytest.mark.asyncio
async def test_provider_blocked_retry_finishes_vectors_without_republishing_relational_data(db_session):
    entity = KBKnowledgeEntity(
        id=199,
        company_code="COMP01",
        connection_id=1,
        run_id="run_provider_retry",
        record_key="entity:table:orders",
        entity_type="table",
        table_name="orders",
        approval_status="approved",
        governance_state="approved",
        is_current=1,
        version=1,
    )
    db_session.add(entity)
    row = _create_outbox_row(
        db_session,
        run_id="run_provider_retry",
        record_key=entity.record_key,
        idempotency_key="provider-retry",
    )
    await db_session.flush()

    with patch("config.database.db_manager.SessionLocal", return_value=db_session), patch(
        "knowledge_base.governance.vector_outbox_worker.get_qdrant_client_async",
        return_value=AsyncMock(),
    ), patch(
        "knowledge_base.governance.vector_outbox_worker.init_kb_collection",
        new_callable=AsyncMock,
    ), patch(
        "knowledge_base.governance.vector_outbox_worker.get_gemini_embeddings",
        side_effect=RuntimeError("429 RESOURCE_EXHAUSTED: credits depleted"),
    ):
        first_result = await drain_vector_outbox(batch_size=10, max_batches=1)

    assert first_result["retried"] == 1
    reset_count = await reset_retryable_outbox_rows(
        db_session,
        company_code="COMP01",
        connection_id=1,
        run_id="run_provider_retry",
    )
    assert reset_count == 1
    await update_vector_index_run_checkpoint(
        db_session, "COMP01", 1, "run_provider_retry", phase="vector_queued"
    )
    await db_session.commit()

    mock_qdrant = AsyncMock()
    mock_qdrant.collection_exists.return_value = True
    with patch("config.database.db_manager.SessionLocal", return_value=db_session), patch(
        "knowledge_base.governance.vector_outbox_worker.get_qdrant_client_async",
        return_value=mock_qdrant,
    ), patch(
        "knowledge_base.governance.vector_outbox_worker.init_kb_collection",
        new_callable=AsyncMock,
    ), patch(
        "knowledge_base.governance.vector_outbox_worker.get_gemini_embeddings",
        return_value=[[0.1] * 768],
    ):
        retry_result = await drain_vector_outbox(batch_size=10, max_batches=1)

    refreshed_row = (
        await db_session.execute(select(KBVectorOutbox).where(KBVectorOutbox.id == row.id))
    ).scalar_one()
    checkpoint = (
        await db_session.execute(
            select(KBVectorIndexRun).where(KBVectorIndexRun.run_id == "run_provider_retry")
        )
    ).scalar_one()
    refreshed_entity = (
        await db_session.execute(select(KBKnowledgeEntity).where(KBKnowledgeEntity.id == entity.id))
    ).scalar_one()

    assert retry_result["completed"] == 1
    assert refreshed_row.status == VectorOutboxStatus.COMPLETED.value
    assert checkpoint.status == "vector_completed"
    assert refreshed_entity.is_current == 1
    assert refreshed_entity.version == 1


@pytest.mark.asyncio
async def test_drain_vector_outbox_retries_init_after_prewarm_failure(db_session):
    _create_outbox_row(db_session, record_key="key1", idempotency_key="k1")

    mock_qdrant = AsyncMock()
    mock_qdrant.upsert = AsyncMock()
    mock_init_collection = AsyncMock(side_effect=[RuntimeError("prewarm failed"), None])

    with patch("config.database.db_manager.SessionLocal", return_value=db_session), \
         patch("knowledge_base.governance.vector_outbox_worker.get_qdrant_client_async", return_value=mock_qdrant), \
         patch("knowledge_base.governance.vector_outbox_worker.init_kb_collection", mock_init_collection), \
         patch("knowledge_base.governance.vector_outbox_worker.get_gemini_embeddings", return_value=[[0.1] * 768]):
        res = await drain_vector_outbox(batch_size=10, max_batches=1)

    assert res["completed"] == 1
    assert res["retried"] == 0
    assert mock_init_collection.await_count == 2


@pytest.mark.asyncio
async def test_drain_vector_outbox_does_not_initialize_delete_only_collection(db_session):
    _create_outbox_row(
        db_session,
        operation="delete",
        idempotency_key="k_delete",
    )

    mock_qdrant = AsyncMock()
    mock_qdrant.collection_exists.return_value = False
    mock_init_collection = AsyncMock()

    with patch("config.database.db_manager.SessionLocal", return_value=db_session), \
         patch("knowledge_base.governance.vector_outbox_worker.get_qdrant_client_async", return_value=mock_qdrant), \
         patch("knowledge_base.governance.vector_outbox_worker.init_kb_collection", mock_init_collection):
        res = await drain_vector_outbox(batch_size=10, max_batches=1)

    assert res["completed"] == 1
    assert mock_init_collection.await_count == 0


@pytest.mark.asyncio
async def test_qdrant_failure_leaves_mysql_intact_and_outbox_pending(db_session):
    # 1. Staged & approved MySQL entity
    entity = KBKnowledgeEntity(
        id=99,
        company_code="COMP01",
        connection_id=1,
        run_id="run_qdrant_fail",
        record_key="entity:table:orders",
        entity_type="table",
        table_name="orders",
        approval_status="approved",
        governance_state="approved",
        is_current=1,
        version=1,
    )
    db_session.add(entity)

    # 2. Vector outbox row
    outbox_row = _create_outbox_row(db_session, record_key="entity:table:orders", idempotency_key="k_fail_1")
    await db_session.flush()

    # 3. Simulate Qdrant failure during drain
    with patch("config.database.db_manager.SessionLocal", return_value=db_session), \
         patch("knowledge_base.governance.vector_outbox_worker.process_outbox_row", side_effect=RuntimeError("Qdrant connection down")):
        res = await drain_vector_outbox(batch_size=10, max_batches=1)

    assert res["claimed"] == 1
    assert res["retried"] == 1
    assert res["failed"] == 0

    # 4. Verify outbox row transitioned to PENDING (retryable) with attempts=1
    stmt_ob = select(KBVectorOutbox).where(KBVectorOutbox.id == outbox_row.id)
    ob_res = await db_session.execute(stmt_ob)
    ob_updated = ob_res.scalar_one()
    assert ob_updated.status == VectorOutboxStatus.PENDING.value
    assert ob_updated.attempts == 1
    assert "Qdrant connection down" in (ob_updated.last_error_json or "")

    # 5. Verify MySQL entity remains intact
    stmt_ent = select(KBKnowledgeEntity).where(KBKnowledgeEntity.id == 99)
    ent_res = await db_session.execute(stmt_ent)
    ent_updated = ent_res.scalar_one()
    assert ent_updated.is_current == 1
    assert ent_updated.governance_state == "approved"


@pytest.mark.asyncio
async def test_derive_point_id_version_aware():
    pid_no_ver = derive_point_id("COMP01", 1, "entity:table:orders")
    pid_v1 = derive_point_id("COMP01", 1, "entity:table:orders", 1)
    pid_v2 = derive_point_id("COMP01", 1, "entity:table:orders", 2)

    assert pid_v1 != pid_v2
    assert pid_v1 != pid_no_ver
    assert pid_v2 != pid_no_ver
    assert len(pid_v1) == 36


@pytest.mark.asyncio
async def test_stale_delete_does_not_delete_promoted_upsert_point(db_session):
    # Stale row v1 delete payload
    pid_v1 = derive_point_id("COMP01", 1, "entity:table:orders", 1)
    # Promoted row v2 upsert payload
    pid_v2 = derive_point_id("COMP01", 1, "entity:table:orders", 2)

    row_delete = _create_outbox_row(
        db_session,
        record_key="entity:table:orders",
        record_version=1,
        operation="delete",
        idempotency_key="idem_del_v1",
        payload={
            "company_code": "COMP01",
            "connection_id": 1,
            "record_key": "entity:table:orders",
            "record_version": 1,
            "operation": "delete",
            "collection_name": "knowledge_base_COMP01_1",
            "point_id": pid_v1,
        },
    )

    row_upsert = _create_outbox_row(
        db_session,
        record_key="entity:table:orders",
        record_version=2,
        operation="upsert",
        idempotency_key="idem_ups_v2",
        payload={
            "company_code": "COMP01",
            "connection_id": 1,
            "record_key": "entity:table:orders",
            "record_version": 2,
            "operation": "upsert",
            "collection_name": "knowledge_base_COMP01_1",
            "point_id": pid_v2,
            "vector_text": "entity table: orders v2",
            "metadata": {"record_kind": "entity", "version": 2},
        },
    )

    mock_qdrant = AsyncMock()
    mock_qdrant.collection_exists.return_value = True
    mock_qdrant.delete = AsyncMock()
    mock_qdrant.upsert = AsyncMock()

    with patch("knowledge_base.governance.vector_outbox_worker.get_qdrant_client_async", return_value=mock_qdrant), \
         patch("knowledge_base.governance.vector_outbox_worker.init_kb_collection", new_callable=AsyncMock), \
         patch("knowledge_base.governance.vector_outbox_worker.get_gemini_embeddings", return_value=[[0.1] * 768]):
        await process_outbox_row(row_delete)
        await process_outbox_row(row_upsert)

    # Verify delete targeted pid_v1
    mock_qdrant.delete.assert_called_once()
    delete_kwargs = mock_qdrant.delete.call_args.kwargs
    deleted_points = delete_kwargs["points_selector"].points
    assert deleted_points == [pid_v1]

    # Verify upsert targeted pid_v2
    mock_qdrant.upsert.assert_called_once()
    upsert_kwargs = mock_qdrant.upsert.call_args.kwargs
    upserted_points = upsert_kwargs["points"]
    assert upserted_points[0].id == pid_v2

    # Crucial: pid_v1 != pid_v2, so the delete call did NOT remove the promoted v2 vector
    assert pid_v1 != pid_v2


@pytest.mark.asyncio
async def test_process_outbox_row_uses_explicit_payload_contract(db_session):
    custom_pid = "11111111-2222-3333-4444-555555555555"
    custom_coll = "custom_collection_name"

    row = _create_outbox_row(
        db_session,
        operation="upsert",
        idempotency_key="k_custom_contract",
        payload={
            "company_code": "COMP01",
            "connection_id": 1,
            "record_key": "entity:table:custom",
            "record_version": 1,
            "operation": "upsert",
            "collection_name": custom_coll,
            "point_id": custom_pid,
            "graph_version": "g_run_test_123",
            "vector_text": "custom text",
            "metadata": {"test": "val"},
        },
    )

    mock_qdrant = AsyncMock()
    mock_qdrant.upsert = AsyncMock()

    with patch("knowledge_base.governance.vector_outbox_worker.get_qdrant_client_async", return_value=mock_qdrant), \
         patch("knowledge_base.governance.vector_outbox_worker.init_kb_collection", new_callable=AsyncMock), \
         patch("knowledge_base.governance.vector_outbox_worker.get_gemini_embeddings", return_value=[[0.1] * 768]):
        await process_outbox_row(row)

    mock_qdrant.upsert.assert_called_once()
    kwargs = mock_qdrant.upsert.call_args.kwargs
    assert kwargs["collection_name"] == custom_coll
    assert kwargs["points"][0].id == custom_pid


@pytest.mark.asyncio
async def test_get_qdrant_client_async_raises_runtime_error_when_unreachable():
    from knowledge_base.storage.qdrant_kb_store import get_qdrant_client_async, _async_client

    mock_client = AsyncMock()
    mock_client.get_collections.side_effect = Exception("Connection refused")

    with patch("knowledge_base.storage.qdrant_kb_store._get_qdrant_config", return_value=("remote", "http://10.0.2.172:6333", None)), \
         patch("knowledge_base.storage.qdrant_kb_store.AsyncQdrantClient", return_value=mock_client), \
         patch("knowledge_base.storage.qdrant_kb_store._async_client", None):
        with pytest.raises(RuntimeError) as exc_info:
            await get_qdrant_client_async()

    assert "unreachable" in str(exc_info.value)


@pytest.mark.asyncio
async def test_run_vector_outbox_drain_scheduler():
    from services.scheduled_tasks import run_vector_outbox_drain_scheduler

    with patch("services.scheduled_tasks.dispatch_drain_vector_outbox", new_callable=AsyncMock) as mock_dispatch:
        mock_dispatch.return_value = {"status": "enqueued"}
        await run_vector_outbox_drain_scheduler()
        mock_dispatch.assert_called_once_with(batch_size=50)
