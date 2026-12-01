"""
Quick script to check Qdrant status without creating new instances
Run this ONLY when the main server is stopped
"""
import sys
import os

sys.path.insert(0, os.path.dirname(__file__))

from qdrant_client import QdrantClient

QDRANT_PATH = os.path.join(os.path.dirname(__file__), "..", "qdrant_store")

print(f"Checking Qdrant at: {QDRANT_PATH}")
print(f"Path exists: {os.path.exists(QDRANT_PATH)}")

if not os.path.exists(QDRANT_PATH):
    print("\n❌ Qdrant store does not exist yet")
    print("   Run seed.py first to initialize Qdrant")
    sys.exit(1)

try:
    client = QdrantClient(path=QDRANT_PATH)

    print("\n✓ Successfully connected to Qdrant")

    # Get all collections
    collections = client.get_collections()

    print(f"\n📊 Collections: {len(collections.collections)}")

    if not collections.collections:
        print("   ⚠️  No collections found - Qdrant is empty")
        print("   Run seed.py or use '⬆ Sync' button to populate data")
    else:
        print("\n" + "="*60)
        total_records = 0

        for coll in collections.collections:
            coll_name = coll.name
            info = client.get_collection(coll_name)
            points_count = info.points_count
            total_records += points_count

            print(f"  {coll_name}: {points_count} records")

        print("="*60)
        print(f"\n✓ Total records across all collections: {total_records}")

except Exception as e:
    print(f"\n❌ Error: {e}")
    print("\nIf you see 'already accessed by another instance', make sure:")
    print("  1. The FastAPI server (uvicorn) is stopped")
    print("  2. No other Python processes are using Qdrant")
    print("  3. Run: taskkill /F /IM python.exe (Windows) or pkill python (Linux)")
