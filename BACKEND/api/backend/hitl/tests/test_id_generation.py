"""
Test script to verify agent-based ID generation.
Creates test records and verifies they get IDs like a1-1, a4-36, etc.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from database import SessionLocal, Base, engine
from models import Agent1Table, Agent4Constraint, Agent5Metric
from main import generate_agent_id, AGENT_MODELS

# Create tables
Base.metadata.create_all(bind=engine)

def test_id_generation():
    """Test that IDs are generated in the format a{agent_num}-{count}"""
    db = SessionLocal()

    print("Testing ID Generation...")
    print("=" * 60)

    # Test Agent 1
    print("\n1. Testing Agent 1 (Tables)...")
    model1 = AGENT_MODELS["agent1"]

    # Check current count
    current_count = db.query(model1).count()
    print(f"   Current agent1 records: {current_count}")

    # Generate ID
    new_id = generate_agent_id(db, "agent1", model1)
    expected_id = f"a1-{current_count + 1}"
    print(f"   Generated ID: {new_id}")
    print(f"   Expected ID:  {expected_id}")
    assert new_id == expected_id, f"ID mismatch! Got {new_id}, expected {expected_id}"
    print("   [PASS]")

    # Create the record
    record1 = model1(
        id=new_id,
        tablename="test_table_1",
        embedding_text="Test table for ID generation",
        confidence=0.9
    )
    db.add(record1)
    db.commit()
    print(f"   Created record with ID: {new_id}")

    # Test Agent 4
    print("\n2. Testing Agent 4 (Constraints)...")
    model4 = AGENT_MODELS["agent4"]

    current_count = db.query(model4).count()
    print(f"   Current agent4 records: {current_count}")

    new_id = generate_agent_id(db, "agent4", model4)
    expected_id = f"a4-{current_count + 1}"
    print(f"   Generated ID: {new_id}")
    print(f"   Expected ID:  {expected_id}")
    assert new_id == expected_id, f"ID mismatch! Got {new_id}, expected {expected_id}"
    print("   [PASS]")

    record4 = model4(
        id=new_id,
        table="test_table",
        column="test_column",
        embedding_text="Test constraint for ID generation",
        confidence=0.95
    )
    db.add(record4)
    db.commit()
    print(f"   Created record with ID: {new_id}")

    # Test Agent 5
    print("\n3. Testing Agent 5 (Metrics)...")
    model5 = AGENT_MODELS["agent5"]

    current_count = db.query(model5).count()
    print(f"   Current agent5 records: {current_count}")

    new_id = generate_agent_id(db, "agent5", model5)
    expected_id = f"a5-{current_count + 1}"
    print(f"   Generated ID: {new_id}")
    print(f"   Expected ID:  {expected_id}")
    assert new_id == expected_id, f"ID mismatch! Got {new_id}, expected {expected_id}"
    print("   [PASS]")

    record5 = model5(
        id=new_id,
        metric_name="test_metric",
        table="test_table",
        column="test_column",
        embedding_text="Test metric for ID generation",
        confidence=0.95
    )
    db.add(record5)
    db.commit()
    print(f"   Created record with ID: {new_id}")

    # Test sequential IDs
    print("\n4. Testing Sequential ID Generation...")
    print("   Creating 3 more records for agent4...")

    for i in range(3):
        current_count = db.query(model4).count()
        new_id = generate_agent_id(db, "agent4", model4)
        expected_id = f"a4-{current_count + 1}"

        assert new_id == expected_id, f"Sequential ID mismatch! Got {new_id}, expected {expected_id}"

        record = model4(
            id=new_id,
            table=f"test_table_{i}",
            column=f"test_column_{i}",
            embedding_text=f"Test constraint {i}",
            confidence=0.95
        )
        db.add(record)
        db.commit()
        print(f"   Created record {i+1}/3 with ID: {new_id}")

    print("   [PASS]")

    # Final summary
    print("\n" + "=" * 60)
    print("SUMMARY:")
    print("=" * 60)
    for agent_name, model in AGENT_MODELS.items():
        count = db.query(model).count()
        if count > 0:
            print(f"  {agent_name}: {count} record(s)")

    print("\n[ALL TESTS PASSED!]")
    print("=" * 60)

    db.close()

if __name__ == "__main__":
    test_id_generation()
