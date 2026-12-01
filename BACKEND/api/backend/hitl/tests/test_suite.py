#!/usr/bin/env python3
"""
Comprehensive test suite for HITL Multi-Agent KB Manager
Tests all CRUD operations, bulk operations, filtering, versioning, and search
"""

import requests
import json
import time
from typing import Dict, List

API_URL = "http://127.0.0.1:8000"
AGENTS = ["agent1", "agent2", "agent3", "agent4", "agent5", "agent6", "agent7", "agent8", "agent9", "agent10"]

class TestRunner:
    def __init__(self):
        self.passed = 0
        self.failed = 0
        self.test_records = {}
    
    def test(self, name: str, fn):
        """Run a test and track results"""
        try:
            fn()
            print(f"✓ {name}")
            self.passed += 1
        except AssertionError as e:
            print(f"✗ {name}: {e}")
            self.failed += 1
        except Exception as e:
            print(f"✗ {name}: {type(e).__name__}: {e}")
            self.failed += 1
    
    def summary(self):
        """Print test summary"""
        total = self.passed + self.failed
        print(f"\n{'='*60}")
        print(f"Tests: {self.passed}/{total} passed")
        if self.failed > 0:
            print(f"Failed: {self.failed}")
        print(f"{'='*60}\n")
        return self.failed == 0

runner = TestRunner()

# ─────────────────────────────────────────────────────────────────────────────
# HEALTH & STATUS TESTS
# ─────────────────────────────────────────────────────────────────────────────

def test_health():
    r = requests.get(f"{API_URL}/health")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    data = r.json()
    assert data["api"] == "ok", "API not ok"

def test_embed_status():
    r = requests.get(f"{API_URL}/embed/status")
    assert r.status_code == 200
    data = r.json()
    assert "running" in data

def test_agent_stats():
    r = requests.get(f"{API_URL}/stats/agents")
    assert r.status_code == 200
    data = r.json()
    assert "agents" in data
    assert len(data["agents"]) == 11

runner.test("Health check", test_health)
runner.test("Embed status", test_embed_status)
runner.test("Agent statistics", test_agent_stats)

# ─────────────────────────────────────────────────────────────────────────────
# CRUD TESTS
# ─────────────────────────────────────────────────────────────────────────────

def test_create_record():
    """Test creating a record"""
    data = {
        "tablename": "test_table",
        "primarykey": ["id"],
        "business_purpose": "Test table for HITL",
        "embedding_text": "Test table with primary key"
    }
    r = requests.post(f"{API_URL}/agent1/records", json=data)
    assert r.status_code == 201, f"Expected 201, got {r.status_code}: {r.text}"
    record = r.json()
    assert record["id"]
    runner.test_records["agent1_test"] = record["id"]
    return record["id"]

def test_get_record():
    """Test retrieving a record"""
    record_id = runner.test_records.get("agent1_test")
    if not record_id:
        print("Skipping get_record (no test record)")
        return
    
    r = requests.get(f"{API_URL}/agent1/records/{record_id}")
    assert r.status_code == 200
    record = r.json()
    assert record["id"] == record_id

def test_list_records():
    """Test listing records"""
    r = requests.get(f"{API_URL}/agent1/records?page=1&page_size=10")
    assert r.status_code == 200
    data = r.json()
    assert "items" in data
    assert "total" in data
    assert data["page"] == 1

def test_update_record():
    """Test updating a record"""
    record_id = runner.test_records.get("agent1_test")
    if not record_id:
        print("Skipping update_record (no test record)")
        return
    
    data = {
        "business_purpose": "Updated test table",
        "embedding_text": "Updated embedding text"
    }
    r = requests.put(f"{API_URL}/agent1/records/{record_id}", json=data)
    assert r.status_code == 200
    record = r.json()
    assert record["business_purpose"] == "Updated test table"

def test_delete_record():
    """Test deleting a record"""
    record_id = runner.test_records.get("agent1_test")
    if not record_id:
        print("Skipping delete_record (no test record)")
        return
    
    r = requests.delete(f"{API_URL}/agent1/records/{record_id}")
    assert r.status_code == 200
    
    # Verify it's soft-deleted
    r = requests.get(f"{API_URL}/agent1/records/{record_id}")
    assert r.status_code == 200
    record = r.json()
    assert record["deleted_at"] is not None

runner.test("Create record", test_create_record)
runner.test("Get record", test_get_record)
runner.test("List records", test_list_records)
runner.test("Update record", test_update_record)
runner.test("Delete record", test_delete_record)

# ─────────────────────────────────────────────────────────────────────────────
# BULK OPERATIONS TESTS
# ─────────────────────────────────────────────────────────────────────────────

def test_bulk_create():
    """Create multiple records for bulk testing"""
    ids = []
    for i in range(3):
        data = {
            "tablename": f"bulk_test_{i}",
            "business_purpose": f"Bulk test table {i}",
            "embedding_text": f"Bulk test {i}"
        }
        r = requests.post(f"{API_URL}/agent1/records", json=data)
        if r.status_code == 201:
            ids.append(r.json()["id"])
    runner.test_records["bulk_ids"] = ids
    assert len(ids) >= 2, "Failed to create bulk test records"

def test_bulk_update():
    """Test bulk update"""
    ids = runner.test_records.get("bulk_ids", [])
    if not ids:
        print("Skipping bulk_update (no bulk records)")
        return
    
    data = {
        "ids": ids[:2],
        "data": {"business_purpose": "Bulk updated"}
    }
    r = requests.post(f"{API_URL}/agent1/bulk-update", json=data)
    assert r.status_code == 200
    result = r.json()
    assert result["updated"] >= 1

def test_bulk_delete():
    """Test bulk delete"""
    ids = runner.test_records.get("bulk_ids", [])
    if not ids:
        print("Skipping bulk_delete (no bulk records)")
        return
    
    data = {"ids": ids}
    r = requests.post(f"{API_URL}/agent1/bulk-delete", json=data)
    assert r.status_code == 200
    result = r.json()
    assert result["deleted"] >= 1

runner.test("Bulk create", test_bulk_create)
runner.test("Bulk update", test_bulk_update)
runner.test("Bulk delete", test_bulk_delete)

# ─────────────────────────────────────────────────────────────────────────────
# FILTERING & SORTING TESTS
# ─────────────────────────────────────────────────────────────────────────────

def test_filter_records():
    """Test filtering records"""
    r = requests.get(f"{API_URL}/agent1/records/filter?field=tablename&value=test&operator=contains&page=1&page_size=10")
    assert r.status_code == 200
    data = r.json()
    assert "items" in data
    assert "filter" in data

def test_sort_records():
    """Test sorting records"""
    r = requests.get(f"{API_URL}/agent1/records/sort?sort_by=created_at&order=desc&page=1&page_size=10")
    assert r.status_code == 200
    data = r.json()
    assert "items" in data
    assert data["sort"]["by"] == "created_at"

runner.test("Filter records", test_filter_records)
runner.test("Sort records", test_sort_records)

# ─────────────────────────────────────────────────────────────────────────────
# VERSION HISTORY TESTS
# ─────────────────────────────────────────────────────────────────────────────

def test_create_for_versioning():
    """Create a record for version testing"""
    data = {
        "tablename": "version_test",
        "business_purpose": "Version 1",
        "embedding_text": "Initial version"
    }
    r = requests.post(f"{API_URL}/agent1/records", json=data)
    assert r.status_code == 201
    runner.test_records["version_test_id"] = r.json()["id"]

def test_get_versions():
    """Test getting version history"""
    record_id = runner.test_records.get("version_test_id")
    if not record_id:
        print("Skipping get_versions (no version test record)")
        return
    
    r = requests.get(f"{API_URL}/agent1/records/{record_id}/versions")
    assert r.status_code == 200
    data = r.json()
    assert "versions" in data
    assert data["total_versions"] >= 1

def test_compare_versions():
    """Test comparing versions"""
    record_id = runner.test_records.get("version_test_id")
    if not record_id:
        print("Skipping compare_versions (no version test record)")
        return
    
    # Get versions first
    r = requests.get(f"{API_URL}/agent1/records/{record_id}/versions")
    if r.status_code != 200 or len(r.json()["versions"]) < 2:
        print("Skipping compare_versions (not enough versions)")
        return
    
    r = requests.get(f"{API_URL}/agent1/records/{record_id}/compare?v1=1&v2=2")
    assert r.status_code == 200
    data = r.json()
    assert "differences" in data

runner.test("Create for versioning", test_create_for_versioning)
runner.test("Get versions", test_get_versions)
runner.test("Compare versions", test_compare_versions)

# ─────────────────────────────────────────────────────────────────────────────
# SEARCH TESTS
# ─────────────────────────────────────────────────────────────────────────────

def test_text_search():
    """Test text search"""
    r = requests.get(f"{API_URL}/search?q=test")
    assert r.status_code == 200
    data = r.json()
    assert "results" in data
    assert "query" in data

def test_vector_search():
    """Test vector search"""
    r = requests.get(f"{API_URL}/search/vector?q=table+definition&limit=5")
    assert r.status_code == 200
    data = r.json()
    assert "results" in data
    assert data["method"] == "vector_similarity"

def test_embedding_stats():
    """Test embedding statistics"""
    r = requests.get(f"{API_URL}/embeddings/stats")
    assert r.status_code == 200
    data = r.json()
    assert "collection_name" in data

runner.test("Text search", test_text_search)
runner.test("Vector search", test_vector_search)
runner.test("Embedding stats", test_embedding_stats)

# ─────────────────────────────────────────────────────────────────────────────
# ACTIVITY LOG TESTS
# ─────────────────────────────────────────────────────────────────────────────

def test_activity_log():
    """Test activity log"""
    r = requests.get(f"{API_URL}/activity?limit=50")
    assert r.status_code == 200
    data = r.json()
    assert isinstance(data, list)

def test_activity_stats():
    """Test activity statistics"""
    r = requests.get(f"{API_URL}/stats/activity")
    assert r.status_code == 200
    data = r.json()
    assert "total_actions" in data
    assert "by_action_type" in data

runner.test("Activity log", test_activity_log)
runner.test("Activity stats", test_activity_stats)

# ─────────────────────────────────────────────────────────────────────────────
# SYNC TESTS
# ─────────────────────────────────────────────────────────────────────────────

def test_sync_to_json():
    """Test syncing to JSON"""
    r = requests.post(f"{API_URL}/sync-to-json")
    assert r.status_code == 200
    data = r.json()
    assert "synced" in data
    assert data["synced"] > 0

runner.test("Sync to JSON", test_sync_to_json)

# ─────────────────────────────────────────────────────────────────────────────
# MULTI-AGENT TESTS
# ─────────────────────────────────────────────────────────────────────────────

def test_all_agents_list():
    """Test listing records from all agents"""
    for agent in AGENTS:
        r = requests.get(f"{API_URL}/{agent}/records?page=1&page_size=5")
        assert r.status_code == 200, f"Failed for {agent}"
        data = r.json()
        assert "items" in data

runner.test("All agents list", test_all_agents_list)

# ─────────────────────────────────────────────────────────────────────────────
# RUN ALL TESTS
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print("\n" + "="*60)
    print("HITL Multi-Agent KB Manager - Test Suite")
    print("="*60 + "\n")
    
    success = runner.summary()
    exit(0 if success else 1)
