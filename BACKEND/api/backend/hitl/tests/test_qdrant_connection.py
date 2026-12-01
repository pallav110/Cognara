"""
Test Qdrant connection on port 6333
Checks connection, lists collections, shows record counts
"""
import sys
import os

# Fix Windows console encoding for emojis
if sys.platform == 'win32':
    sys.stdout.reconfigure(encoding='utf-8')

sys.path.insert(0, os.path.dirname(__file__))

from qdrant_service import get_qdrant_client, QDRANT_MODE, QDRANT_URL, QDRANT_PATH

print("=" * 70)
print("QDRANT CONNECTION TEST")
print("=" * 70)

print(f"\n[Configuration]")
print(f"   QDRANT_MODE: {QDRANT_MODE}")
print(f"   QDRANT_URL: {QDRANT_URL}")
print(f"   QDRANT_PATH: {QDRANT_PATH}")

print(f"\n[Connecting]")

try:
    client, mode = get_qdrant_client()

    print(f"\n[SUCCESS] Connected to Qdrant in '{mode}' mode")

    if mode == "remote":
        print(f"   Server: {QDRANT_URL}")
    else:
        print(f"   Local path: {QDRANT_PATH}")

    # Get collections
    collections = client.get_collections()

    print(f"\n[Collections]: {len(collections.collections)}")

    if not collections.collections:
        print("   [WARNING] No collections found - Qdrant is empty")
        print("\n[To populate Qdrant]:")
        print("   1. Use 'Sync' button in UI to sync from SQLite")
        print("   2. Or run: python seed.py (loads from JSON)")
    else:
        print("\n" + "=" * 70)
        total_records = 0

        for coll in collections.collections:
            coll_name = coll.name
            info = client.get_collection(coll_name)
            points_count = info.points_count
            total_records += points_count

            # Show collection details
            print(f"\n  [{coll_name}]")
            print(f"     Records: {points_count:,}")
            print(f"     Vectors: {info.config.params.vectors}")

        print("\n" + "=" * 70)
        print(f"\n[Total records]: {total_records:,}")

except Exception as e:
    print(f"\n[FAILED] Could not connect to Qdrant")
    print(f"   Error: {e}")
    print(f"\n[Troubleshooting]:")
    print(f"   1. If using remote mode (port 6333):")
    print(f"      - Ensure Qdrant server is running")
    print(f"      - Check: docker ps | grep qdrant")
    print(f"      - Or start: docker run -p 6333:6333 qdrant/qdrant")
    print(f"   2. If using local mode:")
    print(f"      - Check if {QDRANT_PATH} exists")
    print(f"      - Try deleting {QDRANT_PATH} and re-running")
    print(f"   3. Check .env file settings (QDRANT_MODE, QDRANT_URL)")
    sys.exit(1)

print("\n" + "=" * 70)
print("[Connection test completed successfully!]")
print("=" * 70)
