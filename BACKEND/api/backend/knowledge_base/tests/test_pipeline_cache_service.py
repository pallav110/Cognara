from unittest.mock import AsyncMock, patch

import pytest

from knowledge_base.governance.pipeline_cache_service import (
    composite_sop_hash,
    load_cached_agent_output,
    load_cached_table_profiles,
    prune_relationship_context_for_b1,
    store_cached_agent_output,
    store_cached_table_profiles,
)


@pytest.mark.asyncio
async def test_profile_cache_load_and_store_round_trip():
    store = {}

    async def fake_get(key):
        return store.get(key)

    async def fake_set(key, data, ttl=300):
        store[key] = data
        return True

    profiles = {
        "orders": {"status": "complete", "row_count": 10, "columns": {}},
        "customers": {"status": "partial", "row_count": 5, "columns": {}},
    }

    with patch("services.cache.get_from_cache", side_effect=fake_get), \
         patch("services.cache.set_in_cache", side_effect=fake_set):
        stored = await store_cached_table_profiles(319, "fp_abc", profiles)
        loaded = await load_cached_table_profiles(319, "fp_abc", ["orders", "customers", "missing"])

    assert stored == 2
    assert set(loaded.keys()) == {"orders", "customers"}
    assert loaded["orders"]["row_count"] == 10


@pytest.mark.asyncio
async def test_agent_output_cache_round_trip():
    store = {}

    async def fake_get(key):
        return store.get(key)

    async def fake_set(key, data, ttl=300):
        store[key] = data
        return True

    records = [{"rule_name": "Revenue", "target_table": "orders"}]
    with patch("services.cache.get_from_cache", side_effect=fake_get), \
         patch("services.cache.set_in_cache", side_effect=fake_set):
        await store_cached_agent_output("fp_abc", "schema_only", "metrics", records)
        loaded = await load_cached_agent_output("fp_abc", "schema_only", "metrics")

    assert loaded == records


def test_composite_sop_hash_is_stable_for_doc_hashes():
    hashes = {"a.pdf": "111", "b.pdf": "222"}
    assert composite_sop_hash(sop_doc_hashes=hashes) == composite_sop_hash(
        sop_doc_hashes={"b.pdf": "222", "a.pdf": "111"}
    )


def test_prune_relationship_context_keeps_top_confidence_edges():
    relationships = [
        {"left_table": "a", "right_table": "b", "confidence": 0.2},
        {"left_table": "c", "right_table": "d", "edge_type": "FK", "origin": "ddl"},
        {"left_table": "e", "right_table": "f", "confidence": 0.9},
    ]
    pruned, full = prune_relationship_context_for_b1(relationships, max_edges=2)

    assert len(full) == 3
    assert len(pruned) == 2
    assert pruned[0]["left_table"] == "c"
    assert pruned[1]["left_table"] == "e"
