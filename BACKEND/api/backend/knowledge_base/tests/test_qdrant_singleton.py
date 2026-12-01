"""
Test that Qdrant client is a singleton — same instance returned on every call.
This prevents the 'already accessed by another instance' error.

Run with: py -m pytest API/backend/knowledge_base/tests/test_qdrant_singleton.py -v -s
"""
import pytest
import sys
from unittest.mock import MagicMock, patch, AsyncMock


@pytest.mark.asyncio
async def test_async_client_is_singleton():
    """get_qdrant_client_async() must return the same instance every call."""
    # Patch AsyncQdrantClient to avoid real file access
    mock_client = AsyncMock()
    mock_constructor = MagicMock(return_value=mock_client)

    with patch("knowledge_base.storage.qdrant_kb_store.AsyncQdrantClient", mock_constructor):
        with patch("knowledge_base.storage.qdrant_kb_store._get_qdrant_config", return_value=("memory", "", "")):
            # Reset singleton before test
            import knowledge_base.storage.qdrant_kb_store as store
            store._async_client = None

            c1 = await store.get_qdrant_client_async()
            c2 = await store.get_qdrant_client_async()
            c3 = await store.get_qdrant_client_async()

            assert c1 is c2 is c3, "Must return same instance every call"
            assert mock_constructor.call_count == 1, f"Constructor called {mock_constructor.call_count} times — must be exactly 1"

    print("✓ Async Qdrant client is singleton (constructor called once)")


def test_sync_client_is_singleton():
    """get_qdrant_client() must return the same instance every call."""
    mock_client = MagicMock()
    mock_constructor = MagicMock(return_value=mock_client)

    # Patch where it's used (inside the store module), not where it's defined
    with patch("knowledge_base.storage.qdrant_kb_store.QdrantClient", mock_constructor):
        with patch("knowledge_base.storage.qdrant_kb_store._get_qdrant_config", return_value=("memory", "", "")):
            import knowledge_base.storage.qdrant_kb_store as store
            store._sync_client = None

            c1 = store.get_qdrant_client()
            c2 = store.get_qdrant_client()
            c3 = store.get_qdrant_client()

            assert c1 is c2 is c3, "Must return same instance every call"
            assert mock_constructor.call_count == 1, f"Constructor called {mock_constructor.call_count} times — must be exactly 1"

    print("✓ Sync Qdrant client is singleton (constructor called once)")


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-s"])
