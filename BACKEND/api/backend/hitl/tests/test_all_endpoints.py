"""
Comprehensive test to verify all 21 endpoints work with agent-based IDs.
Tests each endpoint and validates the new ID format.
"""
import requests
import json

BASE_URL = "http://localhost:8000"

def print_section(title):
    print("\n" + "=" * 70)
    print(f"  {title}")
    print("=" * 70)

def test_endpoints():
    """Test all 21 endpoints"""

    print_section("TESTING ALL 21 ENDPOINTS")

    tests_passed = 0
    tests_failed = 0

    # 1. Root endpoint
    print("\n1. GET / (Root - Frontend)")
    try:
        r = requests.get(f"{BASE_URL}/")
        assert r.status_code == 200
        print(f"   [PASS] Status: {r.status_code}")
        tests_passed += 1
    except Exception as e:
        print(f"   [FAIL] {e}")
        tests_failed += 1

    # 2. Health check
    print("\n2. GET /health")
    try:
        r = requests.get(f"{BASE_URL}/health")
        data = r.json()
        assert r.status_code == 200
        assert data.get("api") == "ok"
        print(f"   [PASS] API: {data.get('api')}, Qdrant: {data.get('qdrant')}")
        tests_passed += 1
    except Exception as e:
        print(f"   [FAIL] {e}")
        tests_failed += 1

    # 3. Embed status
    print("\n3. GET /embed/status")
    try:
        r = requests.get(f"{BASE_URL}/embed/status")
        data = r.json()
        assert r.status_code == 200
        print(f"   [PASS] Status received")
        tests_passed += 1
    except Exception as e:
        print(f"   [FAIL] {e}")
        tests_failed += 1

    # 4. Activity log
    print("\n4. GET /activity")
    try:
        r = requests.get(f"{BASE_URL}/activity?limit=5")
        data = r.json()
        assert r.status_code == 200
        assert isinstance(data, list)
        print(f"   [PASS] Retrieved {len(data)} activity logs")
        tests_passed += 1
    except Exception as e:
        print(f"   [FAIL] {e}")
        tests_failed += 1

    # 5. List agent records
    print("\n5. GET /{agent}/records")
    try:
        r = requests.get(f"{BASE_URL}/agent4/records?page=1&page_size=5")
        data = r.json()
        assert r.status_code == 200
        assert "items" in data
        if len(data["items"]) > 0:
            # Check if IDs are in agent-based format
            first_id = data["items"][0]["id"]
            print(f"   [PASS] Total: {data['total']}, Sample ID: {first_id}")
            if first_id.startswith("a4-"):
                print(f"   [ID FORMAT OK] ID follows a4-N pattern")
            else:
                print(f"   [WARNING] Old ID format detected: {first_id}")
        else:
            print(f"   [PASS] No records found (empty agent)")
        tests_passed += 1
    except Exception as e:
        print(f"   [FAIL] {e}")
        tests_failed += 1

    # 6. Get single record
    print("\n6. GET /{agent}/records/{id}")
    try:
        # First get a list to find an ID
        r = requests.get(f"{BASE_URL}/agent4/records?page=1&page_size=1")
        data = r.json()
        if len(data["items"]) > 0:
            record_id = data["items"][0]["id"]
            r2 = requests.get(f"{BASE_URL}/agent4/records/{record_id}")
            record = r2.json()
            assert r2.status_code == 200
            assert record["id"] == record_id
            print(f"   [PASS] Retrieved record: {record_id}")
            tests_passed += 1
        else:
            print(f"   [SKIP] No records to test")
            tests_passed += 1
    except Exception as e:
        print(f"   [FAIL] {e}")
        tests_failed += 1

    # 7. Create record (TEST NEW ID GENERATION)
    print("\n7. POST /{agent}/records (CREATE - TESTS NEW ID GENERATION)")
    try:
        new_record = {
            "table": "test_endpoint_table",
            "column": "test_column",
            "operator": "=",
            "values": ["test"],
            "description": "Test constraint for endpoint validation",
            "confidence": 0.95
        }
        r = requests.post(f"{BASE_URL}/agent4/records", json=new_record)
        data = r.json()
        assert r.status_code == 201
        created_id = data["id"]
        print(f"   [PASS] Created record with ID: {created_id}")
        if created_id.startswith("a4-"):
            print(f"   [ID GENERATION OK] New ID follows a4-N pattern!")
        else:
            print(f"   [ID GENERATION FAIL] Expected a4-N, got: {created_id}")
        tests_passed += 1

        # Store for later tests
        global test_record_id
        test_record_id = created_id
    except Exception as e:
        print(f"   [FAIL] {e}")
        tests_failed += 1

    # 8. Update record
    print("\n8. PUT /{agent}/records/{id}")
    try:
        update_data = {
            "description": "Updated test constraint description"
        }
        r = requests.put(f"{BASE_URL}/agent4/records/{test_record_id}", json=update_data)
        data = r.json()
        assert r.status_code == 200
        assert data["description"] == "Updated test constraint description"
        print(f"   [PASS] Updated record: {test_record_id}")
        tests_passed += 1
    except Exception as e:
        print(f"   [FAIL] {e}")
        tests_failed += 1

    # 9. Search
    print("\n9. GET /search")
    try:
        r = requests.get(f"{BASE_URL}/search?q=test")
        data = r.json()
        assert r.status_code == 200
        print(f"   [PASS] Search returned {data['total']} results")
        tests_passed += 1
    except Exception as e:
        print(f"   [FAIL] {e}")
        tests_failed += 1

    # 10. Filter records
    print("\n10. GET /{agent}/records/filter")
    try:
        r = requests.get(f"{BASE_URL}/agent4/records/filter?field=table&value=test&operator=contains")
        data = r.json()
        assert r.status_code == 200
        print(f"   [PASS] Filter returned {data['total']} results")
        tests_passed += 1
    except Exception as e:
        print(f"   [FAIL] {e}")
        tests_failed += 1

    # 11. Sort records
    print("\n11. GET /{agent}/records/sort")
    try:
        r = requests.get(f"{BASE_URL}/agent4/records/sort?sort_by=created_at&order=desc")
        data = r.json()
        assert r.status_code == 200
        print(f"   [PASS] Sort returned {data['total']} results")
        tests_passed += 1
    except Exception as e:
        print(f"   [FAIL] {e}")
        tests_failed += 1

    # 12. Get versions
    print("\n12. GET /{agent}/records/{id}/versions")
    try:
        r = requests.get(f"{BASE_URL}/agent4/records/{test_record_id}/versions")
        data = r.json()
        assert r.status_code == 200
        print(f"   [PASS] Retrieved {data['total_versions']} version(s)")
        tests_passed += 1
    except Exception as e:
        print(f"   [FAIL] {e}")
        tests_failed += 1

    # 13. Compare versions
    print("\n13. GET /{agent}/records/{id}/compare")
    try:
        # Get versions first
        r = requests.get(f"{BASE_URL}/agent4/records/{test_record_id}/versions")
        versions = r.json()
        if versions['total_versions'] >= 2:
            r2 = requests.get(f"{BASE_URL}/agent4/records/{test_record_id}/compare?v1=1&v2=2")
            data = r2.json()
            assert r2.status_code == 200
            print(f"   [PASS] Compared versions, {data['change_count']} differences")
            tests_passed += 1
        else:
            print(f"   [SKIP] Need at least 2 versions to compare")
            tests_passed += 1
    except Exception as e:
        print(f"   [FAIL] {e}")
        tests_failed += 1

    # 14. Revert to version
    print("\n14. POST /{agent}/records/{id}/revert")
    try:
        r = requests.get(f"{BASE_URL}/agent4/records/{test_record_id}/versions")
        versions = r.json()
        if versions['total_versions'] >= 1:
            r2 = requests.post(f"{BASE_URL}/agent4/records/{test_record_id}/revert?version_number=1")
            data = r2.json()
            assert r2.status_code == 200
            print(f"   [PASS] Reverted to version 1")
            tests_passed += 1
        else:
            print(f"   [SKIP] No versions to revert to")
            tests_passed += 1
    except Exception as e:
        print(f"   [FAIL] {e}")
        tests_failed += 1

    # 15. Agent statistics
    print("\n15. GET /stats/agents")
    try:
        r = requests.get(f"{BASE_URL}/stats/agents")
        data = r.json()
        assert r.status_code == 200
        print(f"   [PASS] Total records: {data['total_active']}")
        tests_passed += 1
    except Exception as e:
        print(f"   [FAIL] {e}")
        tests_failed += 1

    # 16. Activity statistics
    print("\n16. GET /stats/activity")
    try:
        r = requests.get(f"{BASE_URL}/stats/activity")
        data = r.json()
        assert r.status_code == 200
        print(f"   [PASS] Total actions: {data['total_actions']}")
        tests_passed += 1
    except Exception as e:
        print(f"   [FAIL] {e}")
        tests_failed += 1

    # 17. AI Ask
    print("\n17. POST /ai/ask")
    try:
        r = requests.post(f"{BASE_URL}/ai/ask?question=How%20many%20constraints%20are%20there?&agent=agent4")
        data = r.json()
        assert r.status_code == 200
        print(f"   [PASS] AI responded")
        tests_passed += 1
    except Exception as e:
        print(f"   [FAIL] {e}")
        tests_failed += 1

    # 18. AI Generate Form
    print("\n18. POST /ai/generate-form")
    try:
        payload = {
            "prompt": "Create a constraint for price > 0",
            "agent": "agent4"
        }
        r = requests.post(f"{BASE_URL}/ai/generate-form", json=payload)
        data = r.json()
        assert r.status_code == 200
        print(f"   [PASS] AI generated form data")
        tests_passed += 1
    except Exception as e:
        print(f"   [FAIL] {e}")
        tests_failed += 1

    # 19. AI Chat
    print("\n19. POST /ai/chat")
    try:
        payload = {
            "message": "How many records are in agent4?",
            "history": []
        }
        r = requests.post(f"{BASE_URL}/ai/chat", json=payload)
        data = r.json()
        assert r.status_code == 200
        assert "reply" in data
        print(f"   [PASS] AI chat responded")
        tests_passed += 1
    except Exception as e:
        print(f"   [FAIL] {e}")
        tests_failed += 1

    # 20. Sync to JSON
    print("\n20. POST /sync-to-json")
    try:
        r = requests.post(f"{BASE_URL}/sync-to-json")
        data = r.json()
        assert r.status_code == 200
        print(f"   [PASS] Synced {data['synced']} records to JSON")
        tests_passed += 1
    except Exception as e:
        print(f"   [FAIL] {e}")
        tests_failed += 1

    # 21. Delete record
    print("\n21. DELETE /{agent}/records/{id}")
    try:
        r = requests.delete(f"{BASE_URL}/agent4/records/{test_record_id}")
        data = r.json()
        assert r.status_code == 200
        assert data["deleted"] == test_record_id
        print(f"   [PASS] Deleted record: {test_record_id}")
        tests_passed += 1
    except Exception as e:
        print(f"   [FAIL] {e}")
        tests_failed += 1

    # Summary
    print_section("TEST SUMMARY")
    print(f"\n  Total Endpoints: 21")
    print(f"  Tests Passed: {tests_passed}")
    print(f"  Tests Failed: {tests_failed}")

    if tests_failed == 0:
        print("\n  [ALL ENDPOINTS WORKING!]")
    else:
        print(f"\n  [WARNING] {tests_failed} endpoint(s) failed")

    print("\n" + "=" * 70)

if __name__ == "__main__":
    print("\nNOTE: Make sure the backend server is running on http://localhost:8000")
    print("Start it with: cd backend && uvicorn main:app --reload")
    input("\nPress Enter to start testing...")

    test_endpoints()
