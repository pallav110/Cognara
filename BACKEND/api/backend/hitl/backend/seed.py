# seed.py
# ─────────────────────────────────────────────────────────────────────────────
# Load data into SQLite
# Priority: Qdrant → SQLite (if Qdrant has data)
# Fallback: JSON → Qdrant → SQLite (if Qdrant empty)
# ─────────────────────────────────────────────────────────────────────────────

import json
import os
import sys
from datetime import datetime, timezone

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from hitl_database import engine, SessionLocal, Base
from hitl_models import (
    Agent1Table, Agent2Column, Agent3Join, Agent4Constraint, Agent5Metric,
    Agent6DerivedLogic, Agent7BusinessRule, Agent8RoleMapping, Agent9Flow,
    Agent10KPI
)
from qdrant_service import QdrantService
import embedding_service as emb

# Paths
KB_PATH = os.path.join(os.path.dirname(__file__), "..", "kboutput.json")

# Agent model mapping
AGENT_MODELS = {
    "agent1": Agent1Table,
    "agent2": Agent2Column,
    "agent3": Agent3Join,
    "agent4": Agent4Constraint,
    "agent5": Agent5Metric,
    "agent6": Agent6DerivedLogic,
    "agent7": Agent7BusinessRule,
    "agent8": Agent8RoleMapping,
    "agent9": Agent9Flow,
    "agent10": Agent10KPI,
}


def coerce_bool(value):
    """Convert various representations to boolean"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.lower() in ("true", "1", "yes")
    return bool(value)


def load_from_qdrant():
    """
    Load data from Qdrant → SQLite
    Used when Qdrant already has data (normal startup)
    """
    print("\n═══ Loading from Qdrant → SQLite ═══")

    qdrant = QdrantService()
    db = SessionLocal()

    # Drop and recreate tables
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)

    total_count = 0

    for agent, model in AGENT_MODELS.items():
        print(f"\n[{agent}] Fetching from Qdrant...")

        # Get all records from Qdrant
        records = qdrant.get_all_records(agent, limit=10000)

        if not records:
            print(f"  No records in {agent}")
            continue

        print(f"  Found {len(records)} records")

        for payload in records:
            try:
                # Extract common fields
                record_id = payload.get("record_id") or payload.get("id")
                embedding_text = payload.get("embedding_text", "")
                confidence = payload.get("confidence", 0.75)

                # Remove metadata fields before creating record
                clean_payload = {k: v for k, v in payload.items()
                                if k not in ["record_id", "agent", "timestamp"]}

                # Create SQLite record
                record_data = {
                    "id": record_id,
                    "embedding_text": embedding_text,
                    "confidence": confidence,
                    "embed_status": "completed",  # Already embedded in Qdrant
                    **clean_payload
                }

                record = model(**record_data)
                db.add(record)
                total_count += 1

            except Exception as e:
                print(f"  Error loading {record_id}: {e}")
                continue

        db.commit()
        print(f"  ✓ Loaded {len(records)} records into SQLite")

    db.close()
    print(f"\n✓ Total: {total_count} records loaded from Qdrant → SQLite")
    return total_count


def load_from_json():
    """
    Load data from JSON → Qdrant → SQLite
    Used for initial migration when Qdrant is empty
    """
    print("\n═══ Loading from JSON → Qdrant → SQLite ═══")

    if not os.path.exists(KB_PATH):
        print(f"✗ JSON file not found: {KB_PATH}")
        return 0

    with open(KB_PATH) as f:
        data = json.load(f)

    # Handle both formats
    if isinstance(data, dict) and "knowledgebase" in data:
        kb = data["knowledgebase"]
    else:
        kb = data

    # Drop and recreate tables
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)

    qdrant = QdrantService()
    qdrant.initialize_collections()

    db = SessionLocal()
    count = 0
    agent_counters = {}

    for item in kb:
        agent = item.get("sourceagent", item.get("source_agent", "unknown"))
        record_type = item.get("type", "unknown")
        sd = item.get("structureddata", item.get("structured_data", {}))
        embedding_text = item.get("embeddingtext", item.get("embedding_text", ""))
        confidence = item.get("confidence", 0.75)

        # Generate agent-based ID
        if agent not in agent_counters:
            agent_counters[agent] = 0
        agent_counters[agent] += 1

        agent_num = agent.replace("agent", "")
        unique_id = f"a{agent_num}-{agent_counters[agent]}"

        model = AGENT_MODELS.get(agent)
        if not model:
            continue

        try:
            # Prepare record data
            record_data = {
                "id": unique_id,
                "embedding_text": embedding_text,
                "confidence": confidence,
                "embed_status": "completed"
            }

            # Add structured data fields
            for key, value in sd.items():
                if hasattr(model, key):
                    # Type coercion
                    col = getattr(model, key).type
                    if hasattr(col, 'python_type'):
                        if col.python_type == bool:
                            value = coerce_bool(value)

                    record_data[key] = value

            # Create SQLite record
            record = model(**record_data)
            db.add(record)

            # Create Qdrant record (with embeddings)
            qdrant_payload = {**record_data}
            qdrant.upsert_record(
                agent=agent,
                record_id=unique_id,
                payload=qdrant_payload,
                generate_embeddings=True
            )

            count += 1

        except Exception as ex:
            print(f"  Error processing {unique_id}: {str(ex)}")
            continue

    db.commit()
    db.close()

    print(f"\n✓ Seeded {count} records from JSON → Qdrant → SQLite")
    return count


def seed():
    """
    Main seed function with Qdrant-first logic

    Flow:
    1. Check if Qdrant has data
    2. If yes: Load from Qdrant → SQLite
    3. If no: Load from JSON → Qdrant → SQLite
    """
    qdrant = QdrantService()

    # Initialize collections
    qdrant.initialize_collections()

    # Check if Qdrant has data
    if qdrant.has_data():
        print("✓ Qdrant has data - loading from Qdrant")
        load_from_qdrant()
    else:
        print("○ Qdrant empty - loading from JSON")
        load_from_json()


if __name__ == "__main__":
    seed()
