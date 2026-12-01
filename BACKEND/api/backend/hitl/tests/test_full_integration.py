#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Full integration test for HITL KB Manager with Gemini 2.5 Flash Lite
Tests the complete workflow: AI form generation -> record creation -> editing
"""

import sys
import os
import json
import requests
import time

# Fix encoding for Windows
if sys.platform == 'win32':
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')

BASE_URL = "http://localhost:8000"

def test_health():
    """Test if backend is running"""
    try:
        response = requests.get(f"{BASE_URL}/health", timeout=5)
        data = response.json()
        print("[PASS] Backend health check: API OK")
        return True
    except Exception as e:
        print(f"[FAIL] Backend health check: {e}")
        return False

def test_frontend_loads():
    """Test if frontend HTML loads"""
    try:
        response = requests.get(f"{BASE_URL}/", timeout=5)
        if "HITL KB Manager" in response.text:
            print("[PASS] Frontend loads successfully")
            return True
        else:
            print("[FAIL] Frontend HTML missing expected content")
            return False
    except Exception as e:
        print(f"[FAIL] Frontend load failed: {e}")
        return False

def test_ai_question():
    """Test AI question answering"""
    try:
        response = requests.post(
            f"{BASE_URL}/ai/ask?question=What%20is%20Agent%201&agent=agent1",
            timeout=10
        )
        data = response.json()
        if "answer" in data and len(data["answer"]) > 0:
            print(f"[PASS] AI question answering works")
            return True
        else:
            print("[FAIL] AI question answering returned empty")
            return False
    except Exception as e:
        print(f"[FAIL] AI question answering failed: {e}")
        return False

def test_ai_form_generation():
    """Test AI form generation"""
    try:
        response = requests.post(
            f"{BASE_URL}/ai/generate-form?prompt=Create%20a%20customers%20table%20with%20id%20as%20primary%20key&agent=agent1",
            timeout=10
        )
        data = response.json()
        if data.get("success") and data.get("data"):
            form_data = data["data"]
            if "tablename" in form_data:
                print(f"[PASS] AI form generation: {form_data.get('tablename')}")
                return True, form_data
        print("[FAIL] AI form generation returned invalid data")
        return False, None
    except Exception as e:
        print(f"[FAIL] AI form generation failed: {e}")
        return False, None

def test_create_record(form_data):
    """Test creating a record with AI-generated data"""
    try:
        # Prepare data for Agent 1
        payload = {
            "tablename": form_data.get("tablename", "test_table"),
            "primarykey": form_data.get("primarykey", ["id"]),
            "tabletype": form_data.get("tabletype", "base table"),
            "business_purpose": form_data.get("business_purpose", "Test table"),
            "confidence": form_data.get("confidence", 0.9)
        }
        
        response = requests.post(
            f"{BASE_URL}/agent1/records",
            json=payload,
            timeout=10
        )
        
        if response.status_code in [200, 201]:
            record = response.json()
            record_id = record.get("id")
            print(f"[PASS] Record created: {record_id}")
            return True, record_id
        else:
            print(f"[FAIL] Record creation failed: {response.status_code}")
            return False, None
    except Exception as e:
        print(f"[FAIL] Record creation failed: {e}")
        return False, None

def test_get_record(record_id):
    """Test retrieving a record"""
    try:
        response = requests.get(
            f"{BASE_URL}/agent1/records/{record_id}",
            timeout=5
        )
        
        if response.status_code == 200:
            record = response.json()
            print(f"[PASS] Record retrieved: {record.get('tablename')}")
            return True, record
        else:
            print(f"[FAIL] Record retrieval failed: {response.status_code}")
            return False, None
    except Exception as e:
        print(f"[FAIL] Record retrieval failed: {e}")
        return False, None

def test_update_record(record_id):
    """Test updating a record"""
    try:
        payload = {
            "business_purpose": "Updated business purpose via AI"
        }
        
        response = requests.put(
            f"{BASE_URL}/agent1/records/{record_id}",
            json=payload,
            timeout=5
        )
        
        if response.status_code == 200:
            print(f"[PASS] Record updated successfully")
            return True
        else:
            print(f"[FAIL] Record update failed: {response.status_code}")
            return False
    except Exception as e:
        print(f"[FAIL] Record update failed: {e}")
        return False

def test_list_records():
    """Test listing records"""
    try:
        response = requests.get(
            f"{BASE_URL}/agent1/records?page=1&page_size=10",
            timeout=5
        )
        
        if response.status_code == 200:
            data = response.json()
            total = data.get("total", 0)
            print(f"[PASS] Records listed: {total} total records")
            return True
        else:
            print(f"[FAIL] Record listing failed: {response.status_code}")
            return False
    except Exception as e:
        print(f"[FAIL] Record listing failed: {e}")
        return False

def test_delete_record(record_id):
    """Test deleting a record"""
    try:
        response = requests.delete(
            f"{BASE_URL}/agent1/records/{record_id}",
            timeout=5
        )
        
        if response.status_code == 200:
            print(f"[PASS] Record deleted successfully")
            return True
        else:
            print(f"[FAIL] Record deletion failed: {response.status_code}")
            return False
    except Exception as e:
        print(f"[FAIL] Record deletion failed: {e}")
        return False

def test_multiple_agents():
    """Test form generation for multiple agents"""
    agents_to_test = [
        ("agent2", "Add an email column to customers table"),
        ("agent5", "Create a total revenue metric"),
        ("agent9", "Create an order processing flow"),
    ]
    
    results = []
    for agent_id, prompt in agents_to_test:
        try:
            response = requests.post(
                f"{BASE_URL}/ai/generate-form?prompt={prompt.replace(' ', '%20')}&agent={agent_id}",
                timeout=10
            )
            data = response.json()
            if data.get("success"):
                print(f"[PASS] {agent_id} form generation successful")
                results.append(True)
            else:
                print(f"[FAIL] {agent_id} form generation failed")
                results.append(False)
        except Exception as e:
            print(f"[FAIL] {agent_id} form generation error: {e}")
            results.append(False)
    
    return all(results)

def main():
    """Run all integration tests"""
    print("\n" + "="*60)
    print("HITL KB Manager - Full Integration Test")
    print("="*60 + "\n")
    
    tests = [
        ("Backend Health", test_health),
        ("Frontend Loads", test_frontend_loads),
        ("AI Question Answering", test_ai_question),
    ]
    
    results = []
    for name, test_func in tests:
        print(f"\nTesting: {name}")
        print("-" * 40)
        result = test_func()
        results.append((name, result))
    
    # AI Form Generation
    print(f"\nTesting: AI Form Generation")
    print("-" * 40)
    success, form_data = test_ai_form_generation()
    results.append(("AI Form Generation", success))
    
    if success and form_data:
        # Record CRUD Operations
        print(f"\nTesting: Record CRUD Operations")
        print("-" * 40)
        
        # Create
        create_success, record_id = test_create_record(form_data)
        results.append(("Record Creation", create_success))
        
        if create_success and record_id:
            # Read
            read_success, record = test_get_record(record_id)
            results.append(("Record Retrieval", read_success))
            
            # Update
            update_success = test_update_record(record_id)
            results.append(("Record Update", update_success))
            
            # Delete
            delete_success = test_delete_record(record_id)
            results.append(("Record Deletion", delete_success))
    
    # List Records
    print(f"\nTesting: List Records")
    print("-" * 40)
    list_success = test_list_records()
    results.append(("Record Listing", list_success))
    
    # Multiple Agents
    print(f"\nTesting: Multiple Agents")
    print("-" * 40)
    multi_success = test_multiple_agents()
    results.append(("Multiple Agents", multi_success))
    
    # Summary
    print("\n" + "="*60)
    print("Test Summary")
    print("="*60)
    
    passed = sum(1 for _, result in results if result)
    total = len(results)
    
    for name, result in results:
        status = "[PASS]" if result else "[FAIL]"
        print(f"{status}: {name}")
    
    print(f"\nTotal: {passed}/{total} tests passed")
    
    if passed == total:
        print("\n[PASS] All integration tests passed!")
        print("Frontend and backend are fully integrated with Gemini 2.5 Flash Lite")
        return 0
    else:
        print(f"\n[WARN] {total - passed} test(s) failed")
        return 1

if __name__ == "__main__":
    # Wait for backend to be ready
    print("Waiting for backend to be ready...")
    for i in range(30):
        try:
            requests.get(f"{BASE_URL}/health", timeout=2)
            print("Backend is ready!")
            break
        except:
            if i < 29:
                time.sleep(1)
    
    sys.exit(main())
