"""Mongo aggregation executor unit tests."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from bson import ObjectId

from simple_nlsql.mongo.executor import run_aggregation


@pytest.mark.asyncio
async def test_run_aggregation_json_safe_rows() -> None:
    oid = ObjectId()
    created = datetime(2024, 1, 15, tzinfo=timezone.utc)
    rows = [{"_id": oid, "status": "shipped", "total": 42.5, "created_at": created}]

    collection = MagicMock()
    collection.aggregate.return_value = rows
    database = MagicMock()
    database.__getitem__.return_value = collection
    client = MagicMock()
    client.__getitem__.return_value = database

    columns, out = await run_aggregation(
        client,
        database_name="proactive_pilot",
        collection_name="orders",
        pipeline=[{"$match": {"status": "shipped"}}, {"$limit": 10}],
        max_time_ms=5000,
    )

    collection.aggregate.assert_called_once()
    assert out[0]["_id"] == str(oid)
    assert out[0]["created_at"] == created.isoformat()
    assert "_id" in columns or "status" in columns


@pytest.mark.asyncio
async def test_run_aggregation_empty_result() -> None:
    collection = MagicMock()
    collection.aggregate.return_value = []
    database = MagicMock()
    database.__getitem__.return_value = collection
    client = MagicMock()
    client.__getitem__.return_value = database

    columns, rows = await run_aggregation(
        client,
        database_name="shop",
        collection_name="orders",
        pipeline=[{"$count": "n"}],
    )
    assert columns == []
    assert rows == []
