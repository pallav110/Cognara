from unittest.mock import AsyncMock, Mock, patch

import pytest
from sqlalchemy.exc import OperationalError

from knowledge_base.governance.staging_service import bulk_upsert_entity_proposals


def _empty_result():
    result = Mock()
    result.scalars.return_value.all.return_value = []
    return result


def _proposal(record_key: str):
    return {
        "record_key": record_key,
        "entity_type": "column",
        "table_name": "orders",
        "column_name": record_key,
        "data_type": "varchar(255)",
    }


@pytest.mark.asyncio
async def test_entity_batch_retries_lock_wait_timeout_and_commits():
    db = Mock()
    db.execute = AsyncMock(side_effect=[_empty_result(), _empty_result()])
    db.flush = AsyncMock(
        side_effect=[
            OperationalError("INSERT", {}, Exception(1205, "Lock wait timeout exceeded")),
            None,
        ]
    )
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.add_all = Mock()

    with patch(
        "knowledge_base.governance.staging_service.asyncio.sleep",
        new_callable=AsyncMock,
    ) as sleep:
        rows = await bulk_upsert_entity_proposals(
            db,
            company_code="ACME",
            connection_id=10,
            run_id="run_1",
            proposals=[_proposal("status")],
            commit_each_batch=True,
            isolated_batch_sessions=False,
        )

    assert len(rows) == 1
    assert db.rollback.await_count == 1
    assert db.commit.await_count == 1
    sleep.assert_awaited_once_with(0.5)


@pytest.mark.asyncio
async def test_entity_batch_deduplicates_record_keys_before_insert():
    db = Mock()
    db.execute = AsyncMock(return_value=_empty_result())
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.add_all = Mock()

    rows = await bulk_upsert_entity_proposals(
        db,
        company_code="ACME",
        connection_id=10,
        run_id="run_1",
        proposals=[_proposal("status"), _proposal("status")],
        commit_each_batch=True,
        isolated_batch_sessions=False,
    )

    assert len(rows) == 1
    assert len(db.add_all.call_args.args[0]) == 1
    db.commit.assert_awaited_once()
    db.rollback.assert_not_awaited()
