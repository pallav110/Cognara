"""Tests for qdrant_kb_store.py's kb_values_{company_code} functions — connection
scoping on point IDs/payload, and the delete-by-connection/table/column helpers."""
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from knowledge_base.storage.qdrant_kb_store import (
    _value_point_id,
    store_kb_values,
    delete_kb_values_by_connection,
    delete_kb_values_by_table,
    delete_kb_values_by_column,
)

class TestValuePointIdScoping:
    def test_same_value_different_connection_gets_different_point_id(self):
        # Two connections under the same company, same table/column/value names —
        # must not collide at the same Qdrant point ID.
        id_a = _value_point_id("1", "orders", "city", "Mumbai")
        id_b = _value_point_id("2", "orders", "city", "Mumbai")
        assert id_a != id_b

    def test_same_connection_same_inputs_stable(self):
        id_a = _value_point_id("1", "orders", "city", "Mumbai")
        id_b = _value_point_id("1", "orders", "city", "Mumbai")
        assert id_a == id_b


class TestStoreKbValues:
    pytestmark = pytest.mark.asyncio

    async def test_empty_entries_short_circuits(self):
        result = await store_kb_values([], "co", "1")
        assert result == {"total": 0, "stored": 0, "failed": 0, "errors": [], "sampled_at": None}

    @patch("knowledge_base.storage.qdrant_kb_store.get_gemini_embeddings", new=AsyncMock(
        return_value=[[0.1] * 768]
    ))
    @patch("knowledge_base.storage.qdrant_kb_store.get_qdrant_client_async")
    @patch("knowledge_base.storage.qdrant_kb_store.init_kb_values_collection", new=AsyncMock())
    async def test_payload_includes_connection_id_and_sampled_at(self, mock_get_client):
        mock_client = MagicMock()
        mock_client.upsert = AsyncMock()
        mock_get_client.return_value = mock_client

        entries = [{"table": "orders", "column": "city", "value": "Mumbai"}]
        result = await store_kb_values(entries, "co", "42")

        assert result["stored"] == 1
        points = mock_client.upsert.call_args.kwargs["points"]
        assert points[0].payload["connection_id"] == "42"
        assert points[0].payload["company_code"] == "co"
        assert "sampled_at" in points[0].payload


class TestDeleteKbValues:
    pytestmark = pytest.mark.asyncio

    @patch("knowledge_base.storage.qdrant_kb_store.get_qdrant_client_async")
    async def test_delete_by_connection_returns_zero_when_collection_missing(self, mock_get_client):
        mock_client = MagicMock()
        mock_client.collection_exists = AsyncMock(return_value=False)
        mock_get_client.return_value = mock_client

        deleted = await delete_kb_values_by_connection("co", "42")
        assert deleted == 0

    @patch("knowledge_base.storage.qdrant_kb_store.get_qdrant_client_async")
    async def test_delete_by_table_calls_client_delete(self, mock_get_client):
        mock_client = MagicMock()
        mock_client.collection_exists = AsyncMock(return_value=True)
        mock_client.count = AsyncMock(return_value=MagicMock(count=3))
        mock_client.delete = AsyncMock()
        mock_get_client.return_value = mock_client

        deleted = await delete_kb_values_by_table("co", "42", ["orders"])
        assert deleted == 3
        mock_client.delete.assert_awaited_once()

    async def test_delete_by_table_empty_list_short_circuits(self):
        assert await delete_kb_values_by_table("co", "42", []) == 0

    @patch("knowledge_base.storage.qdrant_kb_store.get_qdrant_client_async")
    async def test_strict_delete_surfaces_qdrant_failure(self, mock_get_client):
        mock_get_client.side_effect = RuntimeError("qdrant unavailable")

        with pytest.raises(RuntimeError, match="qdrant unavailable"):
            await delete_kb_values_by_table(
                "co", "42", ["orders"], raise_on_error=True
            )

    async def test_delete_by_column_empty_list_short_circuits(self):
        assert await delete_kb_values_by_column("co", "42", "orders", []) == 0
