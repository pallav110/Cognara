"""
Test script to track and confirm newly created records
Monitors which records are created, where they're stored, and their status
"""

import requests
import json
import sqlite3
from datetime import datetime, timezone
import time
from typing import Dict, List

API_URL = "http://127.0.0.1:8000"
DB_PATH = "hitl/backend/hitl.db"

# Agent mapping
AGENTS = {
    'agent1': 'agent1_tables',
    'agent2': 'agent2_columns',
    'agent3': 'agent3_joins',
    'agent4': 'agent4_constraints',
    'agent5': 'agent5_metrics',
    'agent6': 'agent6_derived_logic',
    'agent7': 'agent7_business_rules',
    'agent8': 'agent8_role_mappings',
    'agent9': 'agent9_flows',
    'agent10': 'agent10_kpis',
}

class RecordTracker:
    def __init__(self):
        self.created_records = []
        self.test_results = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "tests": [],
            "summary": {}
        }
    
    def get_db_record_count(self, agent: str) -> int:
        """Get total record count from database for an agent"""
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            table_name = AGENTS.get(agent)
            if not table_name:
                return -1
            cursor.execute(f"SELECT COUNT(*) FROM {table_name} WHERE deleted_at IS NULL")
            count = cursor.fetchone()[0]
            conn.close()
            return count
        except Exception as e:
            print(f"❌ DB Error: {e}")
            return -1
    
    def get_db_record_by_id(self, agent: str, record_id: str) -> Dict:
        """Fetch a specific record from database"""
        try:
            conn = sqlite3.connect(DB_PATH)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            table_name = AGENTS.get(agent)
            if not table_name:
                return None
            cursor.execute(f"SELECT * FROM {table_name} WHERE id = ? AND deleted_at IS NULL", (record_id,))
            row = cursor.fetchone()
            conn.close()
            return dict(row) if row else None
        except Exception as e:
            print(f"❌ DB Error: {e}")
            return None
    
    def test_create_agent1_record(self):
        """Test: Create a new Agent1 (Table) record"""
        print("\n" + "="*70)
        print("TEST 1: Create Agent1 (Table) Record")
        print("="*70)
        
        test_data = {
            "tablename": f"test_table_{int(time.time())}",
            "primarykey": ["id"],
            "pk_source": "explicit",
            "tabletype": "transactional",
            "hasstatuscolumn": True,
            "hastimecolumns": True,
            "business_purpose": "Test table for tracking record creation",
            "confidence": 0.95
        }
        
        print(f"📝 Creating record with data: {json.dumps(test_data, indent=2)}")
        
        try:
            # Get count before
            count_before = self.get_db_record_count('agent1')
            print(f"📊 Records in agent1 BEFORE: {count_before}")
            
            # Create record
            response = requests.post(
                f"{API_URL}/agent1/records",
                json=test_data,
                timeout=10
            )
            
            if response.status_code not in [200, 201]:
                print(f"❌ Failed to create record: {response.status_code}")
                print(f"Response: {response.text}")
                return False
            
            result = response.json()
            record_id = result.get('id')
            print(f"✅ Record created successfully!")
            print(f"   Record ID: {record_id}")
            print(f"   Response: {json.dumps(result, indent=2)}")
            
            # Wait a moment for DB to sync
            time.sleep(0.5)
            
            # Get count after
            count_after = self.get_db_record_count('agent1')
            print(f"📊 Records in agent1 AFTER: {count_after}")
            print(f"   Difference: +{count_after - count_before}")
            
            # Fetch from database
            db_record = self.get_db_record_by_id('agent1', record_id)
            if db_record:
                print(f"✅ Record found in SQLite database!")
                print(f"   Table: agent1_tables")
                print(f"   Fields:")
                for key, value in db_record.items():
                    if value is not None:
                        print(f"      - {key}: {value}")
            else:
                print(f"❌ Record NOT found in database!")
                return False
            
            # Store for later reference
            self.created_records.append({
                "agent": "agent1",
                "id": record_id,
                "table": "agent1_tables",
                "data": test_data,
                "timestamp": datetime.now(timezone.utc).isoformat()
            })
            
            self.test_results["tests"].append({
                "name": "Create Agent1 Record",
                "status": "PASS",
                "record_id": record_id,
                "db_table": "agent1_tables",
                "count_before": count_before,
                "count_after": count_after
            })
            
            return True
            
        except Exception as e:
            print(f"❌ Error: {e}")
            self.test_results["tests"].append({
                "name": "Create Agent1 Record",
                "status": "FAIL",
                "error": str(e)
            })
            return False
    
    def test_create_agent5_record(self):
        """Test: Create a new Agent5 (Metric) record"""
        print("\n" + "="*70)
        print("TEST 2: Create Agent5 (Metric) Record")
        print("="*70)
        
        test_data = {
            "metric_name": f"test_metric_{int(time.time())}",
            "description": "Test metric for tracking record creation",
            "table": "test_table",
            "column": "amount",
            "aggregation": "SUM",
            "formula": "SUM(test_table.amount)",
            "null_handling": "STRICT",
            "bound": True,
            "confidence": 0.88
        }
        
        print(f"📝 Creating record with data: {json.dumps(test_data, indent=2)}")
        
        try:
            # Get count before
            count_before = self.get_db_record_count('agent5')
            print(f"📊 Records in agent5 BEFORE: {count_before}")
            
            # Create record
            response = requests.post(
                f"{API_URL}/agent5/records",
                json=test_data,
                timeout=10
            )
            
            if response.status_code not in [200, 201]:
                print(f"❌ Failed to create record: {response.status_code}")
                print(f"Response: {response.text}")
                return False
            
            result = response.json()
            record_id = result.get('id')
            print(f"✅ Record created successfully!")
            print(f"   Record ID: {record_id}")
            print(f"   Response: {json.dumps(result, indent=2)}")
            
            # Wait a moment for DB to sync
            time.sleep(0.5)
            
            # Get count after
            count_after = self.get_db_record_count('agent5')
            print(f"📊 Records in agent5 AFTER: {count_after}")
            print(f"   Difference: +{count_after - count_before}")
            
            # Fetch from database
            db_record = self.get_db_record_by_id('agent5', record_id)
            if db_record:
                print(f"✅ Record found in SQLite database!")
                print(f"   Table: agent5_metrics")
                print(f"   Fields:")
                for key, value in db_record.items():
                    if value is not None:
                        print(f"      - {key}: {value}")
            else:
                print(f"❌ Record NOT found in database!")
                return False
            
            # Store for later reference
            self.created_records.append({
                "agent": "agent5",
                "id": record_id,
                "table": "agent5_metrics",
                "data": test_data,
                "timestamp": datetime.now(timezone.utc).isoformat()
            })
            
            self.test_results["tests"].append({
                "name": "Create Agent5 Record",
                "status": "PASS",
                "record_id": record_id,
                "db_table": "agent5_metrics",
                "count_before": count_before,
                "count_after": count_after
            })
            
            return True
            
        except Exception as e:
            print(f"❌ Error: {e}")
            self.test_results["tests"].append({
                "name": "Create Agent5 Record",
                "status": "FAIL",
                "error": str(e)
            })
            return False
    
    def test_verify_api_retrieval(self):
        """Test: Verify created records can be retrieved via API"""
        print("\n" + "="*70)
        print("TEST 3: Verify API Retrieval of Created Records")
        print("="*70)
        
        if not self.created_records:
            print("⚠️  No records created yet, skipping verification")
            return False
        
        all_passed = True
        for record_info in self.created_records:
            agent = record_info['agent']
            record_id = record_info['id']
            
            print(f"\n🔍 Retrieving {agent} record: {record_id}")
            
            try:
                response = requests.get(
                    f"{API_URL}/{agent}/records/{record_id}",
                    timeout=10
                )
                
                if response.status_code != 200:
                    print(f"❌ Failed to retrieve: {response.status_code}")
                    all_passed = False
                    continue
                
                api_record = response.json()
                print(f"✅ Retrieved via API successfully!")
                print(f"   Data: {json.dumps(api_record, indent=2)}")
                
            except Exception as e:
                print(f"❌ Error: {e}")
                all_passed = False
        
        self.test_results["tests"].append({
            "name": "Verify API Retrieval",
            "status": "PASS" if all_passed else "FAIL"
        })
        
        return all_passed
    
    def test_json_sync(self):
        """Test: Verify records appear in JSON sync"""
        print("\n" + "="*70)
        print("TEST 4: Verify Records in JSON Sync")
        print("="*70)
        
        if not self.created_records:
            print("⚠️  No records created yet, skipping verification")
            return False
        
        try:
            # Trigger sync
            print("📤 Triggering JSON sync...")
            response = requests.post(
                f"{API_URL}/sync-to-json",
                timeout=30
            )
            
            if response.status_code != 200:
                print(f"❌ Sync failed: {response.status_code}")
                return False
            
            sync_result = response.json()
            print(f"✅ Sync completed!")
            print(f"   Total records synced: {sync_result.get('synced')}")
            
            # Read the JSON file
            with open('hitl/kboutput.json', 'r') as f:
                kb_data = json.load(f)
            
            kb_records = kb_data.get('knowledgebase', [])
            print(f"📊 Total records in kboutput.json: {len(kb_records)}")
            
            # Check if our created records are in the JSON
            found_count = 0
            for record_info in self.created_records:
                record_id = record_info['id']
                found = any(r['id'] == record_id for r in kb_records)
                if found:
                    found_count += 1
                    print(f"✅ Found {record_id} in JSON export")
                else:
                    print(f"❌ NOT found {record_id} in JSON export")
            
            self.test_results["tests"].append({
                "name": "Verify JSON Sync",
                "status": "PASS" if found_count == len(self.created_records) else "PARTIAL",
                "found": found_count,
                "total_created": len(self.created_records)
            })
            
            return found_count == len(self.created_records)
            
        except Exception as e:
            print(f"❌ Error: {e}")
            self.test_results["tests"].append({
                "name": "Verify JSON Sync",
                "status": "FAIL",
                "error": str(e)
            })
            return False
    
    def generate_report(self):
        """Generate and save test report"""
        print("\n" + "="*70)
        print("TEST REPORT SUMMARY")
        print("="*70)
        
        # Summary stats
        total_tests = len(self.test_results["tests"])
        passed_tests = sum(1 for t in self.test_results["tests"] if t.get("status") == "PASS")
        
        print(f"\n📊 Results: {passed_tests}/{total_tests} tests passed")
        print(f"\n📝 Created Records:")
        for i, record in enumerate(self.created_records, 1):
            print(f"   {i}. {record['agent']} - ID: {record['id']}")
            print(f"      Table: {record['table']}")
            print(f"      Created: {record['timestamp']}")
        
        # Save detailed report
        report_file = f"hitl/backend/test_report_{int(time.time())}.json"
        self.test_results["summary"] = {
            "total_tests": total_tests,
            "passed": passed_tests,
            "failed": total_tests - passed_tests,
            "created_records": len(self.created_records),
            "records": self.created_records
        }
        
        with open(report_file, 'w') as f:
            json.dump(self.test_results, f, indent=2)
        
        print(f"\n💾 Detailed report saved to: {report_file}")
        print(f"\n✅ Test execution completed!")
        
        return self.test_results

def main():
    print("\n" + "🔍 "*35)
    print("HITL RECORD CREATION TRACKING TEST")
    print("🔍 "*35)
    
    tracker = RecordTracker()
    
    # Run tests
    tracker.test_create_agent1_record()
    tracker.test_create_agent5_record()
    tracker.test_verify_api_retrieval()
    tracker.test_json_sync()
    
    # Generate report
    tracker.generate_report()

if __name__ == "__main__":
    main()
