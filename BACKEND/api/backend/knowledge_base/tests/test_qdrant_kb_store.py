"""
Tests for Qdrant KB Store — embedding and storing KB records.
"""
import pytest
from unittest.mock import Mock, patch, MagicMock, AsyncMock
from knowledge_base.storage.qdrant_kb_store import (
    kb_record_to_qdrant_payload,
    store_kb_records,
    search_kb_records,
    get_kb_collection_stats,
    connection_id_payload_value,
    connection_id_filter_value,
    connection_id_match_filter,
    get_kb_collection_name,
)

TEST_COMPANY_CODE = "TEST001"
TEST_CONNECTION_ID = 42


class TestKbRecordToQdrantPayload:
    """Tests for converting KB records to Qdrant payloads."""
    
    def test_table_record_conversion(self):
        """Test converting a table record to Qdrant payload."""
        record = {
            "id": "a1-001",
            "type": "table",
            "sourceagent": "agent1",
            "confidence": 0.97,
            "status": "extracted",
            "metadata": {"tags": ["table"]},
            "structureddata": {
                "tablename": "orders",
                "tabletype": "transactional",
                "hasstatuscolumn": True,
                "hastimecolumns": True,
            }
        }
        
        payload = kb_record_to_qdrant_payload(record, TEST_COMPANY_CODE, TEST_CONNECTION_ID)
        
        assert payload["id"] == "a1-001"
        assert payload["type"] == "table"
        assert payload["sourceagent"] == "agent1"
        assert payload["confidence"] == 0.97
        assert payload["company_code"] == TEST_COMPANY_CODE
        assert payload["connection_id"] == TEST_CONNECTION_ID
        assert payload["structureddata"]["tablename"] == "orders"
        assert payload["structureddata"]["tabletype"] == "transactional"
        assert payload["structureddata"]["hasstatuscolumn"] is True
        assert payload["structureddata"]["hastimecolumns"] is True
        assert payload["company_code"] == TEST_COMPANY_CODE
        assert payload["connection_id"] == TEST_CONNECTION_ID
        assert payload["structureddata"]["tablename"] == "orders"
        assert payload["structureddata"]["tabletype"] == "transactional"
        assert payload["structureddata"]["hasstatuscolumn"] is True
        assert payload["structureddata"]["hastimecolumns"] is True
    
    def test_column_record_conversion(self):
        """Test converting a column record to Qdrant payload."""
        record = {
            "id": "a2-042",
            "type": "column",
            "sourceagent": "agent2",
            "confidence": 0.90,
            "status": "extracted",
            "metadata": {"tags": ["column"]},
            "structureddata": {
                "table": "orders",
                "column": "customer_id",
                "datatype": "INT",
                "role": "identifier",
                "aggregation": "NONE",
                "nullable": False,
            }
        }
        
        payload = kb_record_to_qdrant_payload(record, TEST_COMPANY_CODE, TEST_CONNECTION_ID)

        assert payload["type"] == "column"
        assert payload["structureddata"]["table"] == "orders"
        assert payload["structureddata"]["column"] == "customer_id"
        assert payload["structureddata"]["datatype"] == "INT"
        assert payload["structureddata"]["role"] == "identifier"
        assert payload["structureddata"]["aggregation"] == "NONE"
        assert payload["structureddata"]["nullable"] is False
        assert payload["structureddata"]["table"] == "orders"
        assert payload["structureddata"]["column"] == "customer_id"
        assert payload["structureddata"]["datatype"] == "INT"
        assert payload["structureddata"]["role"] == "identifier"
        assert payload["structureddata"]["aggregation"] == "NONE"
        assert payload["structureddata"]["nullable"] is False
        assert "customer_id" in payload["structureddata"].values()
    
    def test_join_record_conversion(self):
        """Test converting a join record to Qdrant payload."""
        record = {
            "id": "a3-001",
            "type": "join",
            "sourceagent": "agent3",
            "confidence": 0.98,
            "status": "extracted",
            "metadata": {"tags": ["join"]},
            "structureddata": {
                "left_table": "orders",
                "left_column": "customer_id",
                "right_table": "customers",
                "right_column": "id",
                "jointype": "INNER",
                "origin": "ddl",
                "edgetype": "FK",
            }
        }
        
        payload = kb_record_to_qdrant_payload(record, TEST_COMPANY_CODE, TEST_CONNECTION_ID)

        assert payload["type"] == "join"
        assert payload["structureddata"]["left_table"] == "orders"
        assert payload["structureddata"]["right_table"] == "customers"
        assert payload["structureddata"]["jointype"] == "INNER"
        assert payload["structureddata"]["origin"] == "ddl"
        assert payload["structureddata"]["edgetype"] == "FK"
        assert payload["structureddata"]["left_column"] == "customer_id"
        assert payload["structureddata"]["right_column"] == "id"
    
    def test_metric_record_conversion(self):
        """Test converting a metric record to Qdrant payload."""
        record = {
            "id": "a5-001",
            "type": "metric",
            "sourceagent": "agent5",
            "confidence": 0.85,
            "status": "extracted",
            "metadata": {"tags": ["metric"]},
            "structureddata": {
                "table": "orders",
                "column": "amount",
                "aggregation": "SUM",
                "bound": True,
            }
        }
        
        payload = kb_record_to_qdrant_payload(record, TEST_COMPANY_CODE, TEST_CONNECTION_ID)

        assert payload["type"] == "metric"
        assert payload["structureddata"]["table"] == "orders"
        assert payload["structureddata"]["column"] == "amount"
        assert payload["structureddata"]["aggregation"] == "SUM"
        assert payload["structureddata"]["bound"] is True
    
    def test_constraint_record_conversion(self):
        """Test converting a constraint record to Qdrant payload."""
        record = {
            "id": "a4-001",
            "type": "constraint",
            "sourceagent": "agent4",
            "confidence": 0.80,
            "status": "extracted",
            "metadata": {"tags": ["constraint"]},
            "structureddata": {
                "table": "orders",
                "column": "status",
                "operator": "IN",
                "bound": True,
            }
        }
        
        payload = kb_record_to_qdrant_payload(record, TEST_COMPANY_CODE, TEST_CONNECTION_ID)

        assert payload["type"] == "constraint"
        assert payload["structureddata"]["table"] == "orders"
        assert payload["structureddata"]["column"] == "status"
        assert payload["structureddata"]["operator"] == "IN"
        assert payload["structureddata"]["bound"] is True


class TestStoreKbRecords:
    """Tests for storing KB records in Qdrant."""

    @pytest.mark.asyncio
    async def test_empty_records_list(self):
        """Test handling of empty records list."""
        result = await store_kb_records(
            [], company_code=TEST_COMPANY_CODE, connection_id=TEST_CONNECTION_ID,
        )

        assert result["total_records"] == 0
        assert result["stored_records"] == 0
        assert result["failed_records"] == 0

    @pytest.mark.asyncio
    @patch("knowledge_base.storage.qdrant_kb_store._get_qdrant_url", create=True, return_value="")
    @patch("knowledge_base.storage.qdrant_kb_store.get_kb_collection_stats", new_callable=AsyncMock)
    @patch("knowledge_base.storage.qdrant_kb_store.get_gemini_embeddings", new_callable=AsyncMock)
    @patch("knowledge_base.storage.qdrant_kb_store.get_qdrant_client_async", new_callable=AsyncMock)
    @patch("knowledge_base.storage.qdrant_kb_store.init_kb_collection", new_callable=AsyncMock)
    async def test_successful_storage(self, mock_init, mock_client, mock_embeddings, mock_stats, mock_qdrant_url):
        """Test successful storage of KB records."""
        mock_init.return_value = None
        mock_stats.return_value = {"points_count": 0, "vectors_count": 0, "status": "green"}
        mock_embeddings.return_value = [
            [0.1, 0.2, 0.3] * 256,  # 768-dim vector
            [0.4, 0.5, 0.6] * 256,
        ]

        mock_qdrant = MagicMock()
        mock_qdrant.upsert = AsyncMock()
        mock_client.return_value = mock_qdrant

        records = [
            {
                "id": "a1-001",
                "type": "table",
                "sourceagent": "agent1",
                "confidence": 0.97,
                "status": "extracted",
                "embeddingtext": "table orders",
                "metadata": {"tags": ["table"]},
                "structureddata": {"tablename": "orders"}
            },
            {
                "id": "a2-001",
                "type": "column",
                "sourceagent": "agent2",
                "confidence": 0.90,
                "status": "extracted",
                "embeddingtext": "column customer_id",
                "metadata": {"tags": ["column"]},
                "structureddata": {"table": "orders", "column": "customer_id"}
            }
        ]

        result = await store_kb_records(
            records, company_code=TEST_COMPANY_CODE, connection_id=TEST_CONNECTION_ID,
        )

        assert result["total_records"] == 2
        assert result["stored_records"] == 2
        assert result["failed_records"] == 0
        assert len(result["errors"]) == 0

        mock_qdrant.upsert.assert_called()

    @pytest.mark.asyncio
    @patch("knowledge_base.storage.qdrant_kb_store._get_qdrant_url", create=True, return_value="")
    @patch("knowledge_base.storage.qdrant_kb_store.get_kb_collection_stats", new_callable=AsyncMock)
    @patch("knowledge_base.storage.qdrant_kb_store.get_gemini_embeddings", new_callable=AsyncMock)
    @patch("knowledge_base.storage.qdrant_kb_store.get_qdrant_client_async", new_callable=AsyncMock)
    @patch("knowledge_base.storage.qdrant_kb_store.init_kb_collection", new_callable=AsyncMock)
    async def test_embedding_failure(self, mock_init, mock_client, mock_embeddings, mock_stats, mock_qdrant_url):
        """Test handling of embedding failure."""
        from knowledge_base.storage.qdrant_kb_store import GeminiEmbeddingFatalError

        mock_init.return_value = None
        mock_stats.return_value = {"points_count": 0, "vectors_count": 0, "status": "green"}
        mock_client.return_value = MagicMock(upsert=AsyncMock())
        mock_embeddings.side_effect = ValueError("API key not configured")

        records = [
            {
                "id": "a1-001",
                "type": "table",
                "embeddingtext": "table orders",
            }
        ]

        with pytest.raises(GeminiEmbeddingFatalError):
            await store_kb_records(
                records, company_code=TEST_COMPANY_CODE, connection_id=TEST_CONNECTION_ID,
            )


class TestSearchKbRecords:
    """Tests for searching KB records."""

    @pytest.mark.asyncio
    async def test_empty_query(self):
        """Test handling of empty query."""
        results = await search_kb_records(
            "", TEST_COMPANY_CODE, TEST_CONNECTION_ID,
        )

        assert results == []

    @pytest.mark.asyncio
    @patch("services.runtime_settings.get_gemini_api_key")
    async def test_missing_api_key(self, mock_api_key):
        """Test handling of missing API key."""
        mock_api_key.return_value = None

        results = await search_kb_records(
            "test query", TEST_COMPANY_CODE, TEST_CONNECTION_ID,
        )

        assert results == []

    @pytest.mark.asyncio
    @patch("knowledge_base.storage.qdrant_kb_store.get_qdrant_client_async", new_callable=AsyncMock)
    @patch("services.runtime_settings.get_gemini_api_key")
    async def test_successful_search(self, mock_api_key, mock_client):
        """Test successful KB search."""
        mock_api_key.return_value = "test-key"

        # Mock Qdrant response
        mock_qdrant = MagicMock()
        mock_client.return_value = mock_qdrant

        mock_hit = MagicMock()
        mock_hit.payload = {
            "id": "a5-001",
            "type": "metric",
            "sourceagent": "agent5",
            "confidence": 0.85,
        }
        mock_hit.score = 0.92

        mock_response = MagicMock()
        mock_response.points = [mock_hit]
        mock_qdrant.query_points = AsyncMock(return_value=mock_response)

        with patch("google.genai.Client") as mock_client_class:
            mock_client_obj = MagicMock()
            mock_client_class.return_value = mock_client_obj

            mock_embed_response = MagicMock()
            mock_embed_response.embeddings = [MagicMock(values=[0.1] * 768)]
            mock_client_obj.models.embed_content.return_value = mock_embed_response

            results = await search_kb_records(
                "total revenue by customer",
                TEST_COMPANY_CODE,
                TEST_CONNECTION_ID,
                use_sparse=False,
            )

            assert len(results) == 1
            assert results[0]["id"] == "a5-001"
            assert results[0]["type"] == "metric"
            assert results[0]["score"] == 0.92


class TestGetKbCollectionStats:
    """Tests for getting KB collection statistics."""

    @pytest.mark.asyncio
    @patch("knowledge_base.storage.qdrant_kb_store.get_qdrant_client_async", new_callable=AsyncMock)
    async def test_get_stats_success(self, mock_client):
        """Test successful retrieval of collection stats."""
        mock_qdrant = AsyncMock()
        mock_client.return_value = mock_qdrant

        mock_collection = MagicMock()
        mock_collection.points_count = 433
        mock_collection.status = "green"
        mock_qdrant.get_collection = AsyncMock(return_value=mock_collection)

        stats = await get_kb_collection_stats(
            TEST_COMPANY_CODE, TEST_CONNECTION_ID,
        )

        assert stats["points_count"] == 433
        assert stats["status"] == "green"

    @pytest.mark.asyncio
    @patch("knowledge_base.storage.qdrant_kb_store.get_qdrant_client_async", new_callable=AsyncMock)
    async def test_get_stats_failure(self, mock_client):
        """Test handling of stats retrieval failure."""
        mock_qdrant = AsyncMock()
        mock_client.return_value = mock_qdrant
        mock_qdrant.get_collection = AsyncMock(side_effect=Exception("Connection failed"))

        stats = await get_kb_collection_stats(
            TEST_COMPANY_CODE, TEST_CONNECTION_ID,
        )

        assert "error" in stats


class TestConnectionIdFilterValue:
    def test_numeric_connection_id_uses_int_for_qdrant_payload(self):
        assert connection_id_payload_value(222) == 222
        assert connection_id_payload_value("222") == 222
        assert isinstance(connection_id_payload_value("222"), int)

    def test_numeric_connection_id_filter_alias(self):
        assert connection_id_filter_value(222) == 222
        assert connection_id_filter_value("222") == 222

    def test_non_numeric_connection_id_is_rejected(self):
        with pytest.raises(ValueError, match="must be an integer"):
            connection_id_payload_value("file-src-1")

    def test_collection_name_sanitizes_company_code(self):
        assert get_kb_collection_name("AUG4CON@OL", 222) == "knowledge_base_AUG4CON_OL_222"

    def test_kb_record_payload_stores_int_connection_id(self):
        record = {
            "id": "a2-001",
            "type": "column",
            "confidence": 0.9,
            "metadata": {"tags": ["column"], "tables": ["orders"]},
            "structureddata": {"table": "orders", "column": "id", "datatype": "INT"},
        }
        payload = kb_record_to_qdrant_payload(record, "COMP", 222)
        assert payload["connection_id"] == 222
        assert isinstance(payload["connection_id"], int)

    def test_connection_id_match_filter_numeric_uses_should(self):
        filt = connection_id_match_filter(222)
        assert filt.min_should is not None
        assert len(filt.min_should.conditions) == 2
        assert filt.min_should.min_count == 1


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
