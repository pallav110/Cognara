"""
Inspect Qdrant collections and show sample records
"""
import sys
import os

if sys.platform == 'win32':
    sys.stdout.reconfigure(encoding='utf-8')

sys.path.insert(0, os.path.dirname(__file__))

from qdrant_service import get_qdrant_client

print("=" * 70)
print("INSPECTING QDRANT DATA")
print("=" * 70)

client, mode = get_qdrant_client()
print(f"\n[Connected] Mode: {mode}")

# Get all collections
collections = client.get_collections()

for coll in collections.collections:
    coll_name = coll.name
    print(f"\n{'=' * 70}")
    print(f"Collection: {coll_name}")
    print(f"{'=' * 70}")

    # Get collection info
    info = client.get_collection(coll_name)
    print(f"Total records: {info.points_count}")

    # Fetch first 3 records to inspect structure
    points, _ = client.scroll(
        collection_name=coll_name,
        limit=3,
        with_payload=True,
        with_vectors=False
    )

    if points:
        print(f"\nSample record structure:")
        first_record = points[0]
        print(f"  Point ID: {first_record.id}")
        print(f"  Payload keys: {list(first_record.payload.keys())}")
        print(f"\n  Full payload:")
        for key, value in first_record.payload.items():
            value_str = str(value)
            if len(value_str) > 100:
                value_str = value_str[:100] + "..."
            print(f"    {key}: {value_str}")
    else:
        print("  [No records found]")

print(f"\n{'=' * 70}")
print("[Inspection completed]")
print(f"{'=' * 70}")
