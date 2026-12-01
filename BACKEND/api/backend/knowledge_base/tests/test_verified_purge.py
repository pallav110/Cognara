from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from knowledge_base.governance.purge_service import (
    PurgeStorageError,
    _invalidate_redis_cache,
)
from knowledge_base.storage.qdrant_kb_store import (
    get_kb_collection_name,
    get_kb_values_collection_name,
    purge_connection_kb_collections_strict,
)
from services.cache import redis_manager


class PurgeRedis:
    def __init__(self, keys=None, error=None):
        self.keys = set(keys or [])
        self.error = error

    async def scan_iter(self, match):
        if self.error:
            raise self.error
        for key in list(self.keys):
            yield key

    async def delete(self, *keys):
        deleted = 0
        for key in keys:
            if key in self.keys:
                self.keys.remove(key)
                deleted += 1
        return deleted


@pytest.mark.asyncio
async def test_redis_purge_propagates_storage_failure():
    original = redis_manager.client
    redis_manager.client = PurgeRedis(error=RuntimeError("redis unavailable"))
    try:
        with pytest.raises(PurgeStorageError) as exc:
            await _invalidate_redis_cache(44)
    finally:
        redis_manager.client = original
    assert exc.value.store == "redis"


@pytest.mark.asyncio
async def test_connection_qdrant_purge_deletes_and_verifies_both_collections():
    company_code = "tenant-a"
    connection_id = 44
    names = {
        get_kb_collection_name(company_code, connection_id): 11,
        get_kb_values_collection_name(company_code, connection_id): 23,
    }

    class FakeQdrant:
        def __init__(self):
            self.collections = dict(names)

        async def collection_exists(self, collection_name):
            return collection_name in self.collections

        async def get_collection(self, collection_name):
            return SimpleNamespace(points_count=self.collections[collection_name])

        async def delete_collection(self, collection_name):
            self.collections.pop(collection_name)

    client = FakeQdrant()
    with patch(
        "knowledge_base.storage.qdrant_kb_store.get_qdrant_client_async",
        new=AsyncMock(return_value=client),
    ):
        deleted = await purge_connection_kb_collections_strict(
            company_code,
            connection_id,
        )

    assert deleted == {"knowledge_base": 11, "kb_values": 23}
    assert client.collections == {}
