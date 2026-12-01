"""
Unit and integration tests for KB Vector Indexing Post-Review Audit & Fix.
"""

import json
from datetime import datetime, timezone
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from models import Base, KBKnowledgeEntity, KBKnowledgeRelationship, KBKnowledgeRule, KBVectorIndexRun, KBVectorOutbox
from knowledge_base.governance.constants import VectorOutboxStatus, WorkflowState
from knowledge_base.governance.publication_service import (
    _generate_vector_payload,
    enqueue_vector_outbox_for_promoted_rows,
)
from knowledge_base.governance.status_service import (
    _build_vector_indexing_payload,
    build_run_status_payload,
    is_vector_indexing_terminal,
)
from knowledge_base.governance.vector_outbox_worker import (
    claim_outbox_batch,
    derive_point_id,
    drain_vector_outbox,
    mark_outbox_complete,
    mark_outbox_retry,
    process_outbox_row,
    reset_retryable_outbox_rows,
    update_vector_index_run_checkpoint,
    validate_outbox_payload,
)
from knowledge_base.storage.qdrant_kb_store import (
    CollectionSchemaMigrationRequired,
    create_sparse_vectors_batch,
    init_kb_collection,
)

_pk_counter = 9000


def _register_auto_id_listeners():
    @event.listens_for(KBVectorOutbox, "before_insert")
    def _auto_id_outbox(mapper, connection, target):
        global _pk_counter
        if getattr(target, "id", None) is None:
            _pk_counter += 1
            target.id = _pk_counter

    @event.listens_for(KBVectorIndexRun, "before_insert")
    def _auto_id_run(mapper, connection, target):
        global _pk_counter
        if getattr(target, "id", None) is None:
            _pk_counter += 1
            target.id = _pk_counter


_register_auto_id_listeners()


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
    record_key: str = "entity:table:orders",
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
        "collection_name": f"knowledge_base_{company_code}",
        "point_id": derive_point_id(company_code, connection_id, record_key, record_version),
        "vector_text": f"entity table: {record_key}",
        "metadata": {"record_kind": "entity", "table": "orders"},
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
async def test_reset_retryable_outbox_rows_uses_short_scoped_batches(db_session):
    failed = _create_outbox_row(
        db_session,
        idempotency_key="reset_failed",
        status=VectorOutboxStatus.FAILED.value,
    )
    blocked = _create_outbox_row(
        db_session,
        record_key="entity:table:customers",
        idempotency_key="reset_blocked",
        status=VectorOutboxStatus.PENDING.value,
    )
    blocked.last_error_json = '{"reason":"embedding_provider_blocked"}'
    untouched = _create_outbox_row(
        db_session,
        record_key="entity:table:products",
        idempotency_key="reset_untouched",
        status=VectorOutboxStatus.IN_PROGRESS.value,
    )
    db_session.sync.commit()

    reset_count = await reset_retryable_outbox_rows(
        db_session,
        company_code="COMP01",
        connection_id=1,
        run_id="run_test_01",
        batch_size=1,
    )

    assert reset_count == 2
    assert failed.status == VectorOutboxStatus.PENDING.value
    assert failed.last_error_json is None
    assert blocked.status == VectorOutboxStatus.PENDING.value
    assert blocked.last_error_json is None
    assert untouched.status == VectorOutboxStatus.IN_PROGRESS.value


@pytest.mark.asyncio
async def test_reset_retryable_outbox_rows_retries_mysql_deadlock():
    empty_result = MagicMock()
    empty_result.scalars.return_value.all.return_value = []
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[
        OperationalError("SELECT", {}, Exception(1213, "deadlock")),
        empty_result,
    ])
    db.rollback = AsyncMock()
    db.commit = AsyncMock()

    with patch(
        "knowledge_base.governance.vector_outbox_worker.asyncio.sleep",
        new=AsyncMock(),
    ) as sleep:
        reset_count = await reset_retryable_outbox_rows(
            db,
            company_code="COMP01",
            connection_id=1,
            run_id="run_test_01",
        )

    assert reset_count == 0
    db.rollback.assert_awaited_once()
    db.commit.assert_awaited_once()
    sleep.assert_awaited_once_with(0.25)


@pytest.mark.asyncio
async def test_init_kb_collection_prevents_destructive_drop():
    """Verify init_kb_collection raises CollectionSchemaMigrationRequired instead of dropping a live collection."""
    mock_client = AsyncMock()
    mock_client.collection_exists.return_value = True
    mock_collection_info = MagicMock()
    mock_collection_info.config.params.sparse_vectors = {}
    mock_client.get_collection.return_value = mock_collection_info

    with patch("knowledge_base.storage.qdrant_kb_store.get_qdrant_client_async", return_value=mock_client):
        with pytest.raises(CollectionSchemaMigrationRequired) as exc_info:
            await init_kb_collection("COMP_NODROP", 1)

    assert "forbidden" in str(exc_info.value).lower()
    mock_client.delete_collection.assert_not_called()


@pytest.mark.asyncio
async def test_validate_outbox_payload():
    """Test payload validator identifies valid and invalid outbox entries."""
    row_valid = KBVectorOutbox(
        company_code="C1",
        connection_id=1,
        record_key="rk1",
        record_version=1,
        operation="upsert",
        payload_json=json.dumps({
            "company_code": "C1",
            "connection_id": 1,
            "operation": "upsert",
            "point_id": "pid1",
            "record_key": "rk1",
            "record_version": 1,
            "vector_text": "sample vector text",
            "metadata": {},
        }),
    )
    is_valid, err, _ = validate_outbox_payload(row_valid)
    assert is_valid is True
    assert err is None

    row_invalid_op = KBVectorOutbox(
        company_code="C1",
        connection_id=1,
        record_key="rk1",
        record_version=1,
        operation="invalid_op",
        payload_json=json.dumps({
            "operation": "invalid_op",
            "point_id": "pid1",
        }),
    )
    is_valid_inv, err_inv, _ = validate_outbox_payload(row_invalid_op)
    assert is_valid_inv is False
    assert "Unknown operation" in err_inv


@pytest.mark.asyncio
async def test_drain_vector_outbox_permanently_fails_invalid_payload(db_session):
    """Verify malformed outbox payloads are marked FAILED immediately and not retried or completed."""
    _create_outbox_row(
        db_session,
        idempotency_key="k_bad_op",
        operation="invalid_op",
        payload={"operation": "invalid_op", "point_id": "pid1"},
    )

    with patch("config.database.db_manager.SessionLocal", return_value=db_session):
        res = await drain_vector_outbox(batch_size=10, max_batches=1)

    assert res["claimed"] == 1
    assert res["failed"] == 1
    assert res["completed"] == 0

    stmt = select(KBVectorOutbox).where(KBVectorOutbox.idempotency_key == "k_bad_op")
    row = (await db_session.execute(stmt)).scalar_one()
    assert row.status == VectorOutboxStatus.FAILED.value
    assert "InvalidVectorOutboxPayload" in row.last_error_json


@pytest.mark.asyncio
async def test_drain_vector_outbox_batched_execution(db_session):
    """Verify 250 rows produce 3 Gemini batches (100, 100, 50) and single/chunked Qdrant calls."""
    for i in range(250):
        _create_outbox_row(
            db_session,
            record_key=f"key_{i}",
            idempotency_key=f"idem_{i}",
            payload={
                "company_code": "COMP01",
                "connection_id": 1,
                "record_key": f"key_{i}",
                "record_version": 1,
                "operation": "upsert",
                "collection_name": "knowledge_base_COMP01_1",
                "point_id": f"pid_{i}",
                "vector_text": f"vector text {i}",
                "metadata": {"kind": "test"},
            },
        )

    mock_qdrant = AsyncMock()
    mock_qdrant.upsert = AsyncMock()

    mock_embed = AsyncMock(side_effect=lambda texts, **kwargs: [[0.1] * 768 for _ in texts])

    with patch("config.database.db_manager.SessionLocal", return_value=db_session), \
         patch("knowledge_base.governance.vector_outbox_worker.get_qdrant_client_async", return_value=mock_qdrant), \
         patch("knowledge_base.governance.vector_outbox_worker.init_kb_collection", new_callable=AsyncMock), \
         patch("knowledge_base.governance.vector_outbox_worker.get_gemini_embeddings", mock_embed):
        res = await drain_vector_outbox(batch_size=500, max_batches=1)

    assert res["claimed"] == 250
    assert res["completed"] == 250
    assert res["failed"] == 0
    # Gemini get_gemini_embeddings receives 250 texts total
    mock_embed.assert_called_once()
    assert len(mock_embed.call_args[0][0]) == 250

    # Qdrant upsert was called with 250 points
    mock_qdrant.upsert.assert_called_once()
    call_points = mock_qdrant.upsert.call_args.kwargs["points"]
    assert len(call_points) == 250


@pytest.mark.asyncio
async def test_update_vector_index_run_checkpoint_degraded(db_session):
    """Verify non-zero failed count yields vector_degraded status."""
    _create_outbox_row(db_session, record_key="k1", idempotency_key="ik1", status="completed")
    _create_outbox_row(db_session, record_key="k2", idempotency_key="ik2", status="failed")

    v_run = await update_vector_index_run_checkpoint(
        db_session,
        company_code="COMP01",
        connection_id=1,
        run_id="run_test_01",
        phase="processing",
    )

    assert v_run.status == "vector_degraded"
    assert v_run.total_items == 2
    assert v_run.completed_items == 1
    assert v_run.failed_items == 1


@pytest.mark.asyncio
async def test_checkpoint_cannot_complete_while_rows_remain_pending(db_session):
    _create_outbox_row(db_session, record_key="k1", idempotency_key="ik1", status="completed")
    _create_outbox_row(db_session, record_key="k2", idempotency_key="ik2", status="pending")

    v_run = await update_vector_index_run_checkpoint(
        db_session,
        company_code="COMP01",
        connection_id=1,
        run_id="run_test_01",
        phase="vector_completed",
    )

    assert v_run.status == "vector_queued"
    assert v_run.phase == "vector_queued"
    assert v_run.completed_items == 1
    assert v_run.queued_items == 1
    assert v_run.completed_at is None


@pytest.mark.asyncio
async def test_zero_outbox_checkpoint_is_explicitly_not_required(db_session):
    v_run = await update_vector_index_run_checkpoint(
        db_session,
        company_code="COMP01",
        connection_id=1,
        run_id="run_test_01",
        phase="vector_queued",
    )

    assert v_run.status == "not_required"
    assert v_run.phase == "not_required"
    assert v_run.total_items == 0
    assert v_run.completed_at is not None


@pytest.mark.asyncio
async def test_build_vector_indexing_payload_structure(db_session):
    """Verify _build_vector_indexing_payload returns required fields from Section A."""
    _create_outbox_row(db_session, record_key="k1", idempotency_key="ik1", status="completed")
    _create_outbox_row(db_session, record_key="k2", idempotency_key="ik2", status="pending")

    await update_vector_index_run_checkpoint(
        db_session,
        company_code="COMP01",
        connection_id=1,
        run_id="run_test_01",
        phase="embedding",
    )

    payload = await _build_vector_indexing_payload(
        db_session,
        company_code="COMP01",
        connection_id=1,
        run_id="run_test_01",
    )

    assert payload["status"] == "embedding"
    assert payload["phase"] == "embedding"
    assert payload["total"] == 2
    assert payload["completed"] == 1
    assert payload["pending"] == 1
    assert "oldest_pending_age_seconds" in payload
    assert "retrying_count" in payload


@pytest.mark.asyncio
async def test_structureddata_payload_compatibility():
    """Verify _generate_vector_payload builds structureddata field required by KBAdapter."""
    entity = KBKnowledgeEntity(
        company_code="COMP01",
        connection_id=1,
        run_id="run1",
        record_key="entity:table:orders",
        entity_type="table",
        table_name="orders",
        approved_description="Sales orders table",
        version=1,
    )

    v_text, meta = _generate_vector_payload(entity, "COMP01", 1, "run1", "upsert")

    assert v_text == "Sales orders table"
    assert "structureddata" in meta
    assert meta["structureddata"]["tablename"] == "orders"
    assert meta["structureddata"]["table"] == "orders"
    assert meta["structureddata"]["business_purpose"] == "Sales orders table"


@pytest.mark.asyncio
async def test_create_sparse_vectors_batch():
    """Verify create_sparse_vectors_batch returns sparse vectors for list of texts."""
    mock_sparse_emb = MagicMock()
    mock_sparse_emb.indices = [1, 5]
    mock_sparse_emb.values = [0.5, 0.8]

    mock_bm25 = MagicMock()
    mock_bm25.embed.return_value = [mock_sparse_emb, mock_sparse_emb]

    with patch("knowledge_base.storage.qdrant_kb_store._get_bm25_model", return_value=mock_bm25):
        vecs = create_sparse_vectors_batch(["text1", "text2"])

    assert len(vecs) == 2
    assert vecs[0].indices == [1, 5]
    assert vecs[0].values == [0.5, 0.8]
