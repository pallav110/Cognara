# embedding_service.py
# ─────────────────────────────────────────────────────────────────────────────
# Handles embedding for all 10 agents using Qdrant as primary storage
# Uses qdrant_service for actual storage operations
# ─────────────────────────────────────────────────────────────────────────────

import os
import uuid
import threading
from typing import Dict, Optional
from dotenv import load_dotenv

# Import configuration from settings and runtime settings
import sys
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
from config.settings import EMBEDDING_MODEL, DENSE_VECTOR_SIZE
from services.runtime_settings import get_gemini_api_key

# Get Gemini API key from runtime settings
GEMINI_API_KEY = get_gemini_api_key()

# Import Qdrant service
from qdrant_service import QdrantService

# ── Configuration ─────────────────────────────────────────────────────────────
qdrant_service = QdrantService()

_AGENT_TO_KB_TYPE = {
    "agent1": "table", "agent2": "column", "agent3": "join",
    "agent4": "constraint", "agent5": "metric", "agent6": "derived_logic",
    "agent7": "business_rule", "agent8": "role_mapping",
    "agent9": "flow", "agent10": "kpi",
}

# ── Job queue — track embed jobs per entry ────────────────────────────────────
# Tracks embedding status for UI syncing indicator
_jobs: dict[str, str] = {}    # job_id → "pending" | "running" | "done" | "error"
_jobs_lock = threading.Lock()
_pending: dict[str, dict] = {}  # job_id → {"action": "upsert"|"delete", "entry": {...}, "agent": "..."}


def enqueue(entry: dict, action: str, agent: str = "agent10", company_code: str = "") -> str:
    """
    Register embed job for background processing

    Args:
        entry: Record data with 'id' and other fields
        action: "upsert" or "delete"
        agent: Agent name (agent1-agent10)
        company_code: Target collection = knowledge_base_{company_code}

    Returns:
        job_id for status tracking
    """
    job_id = str(uuid.uuid4())

    with _jobs_lock:
        _jobs[job_id] = "pending"

        # Keep last 50 completed jobs for status history
        done = [k for k, v in _jobs.items() if v in ("done", "error")]
        for k in done[:-50]:
            del _jobs[k]

    _pending[job_id] = {
        "action": action,
        "entry": entry,
        "agent": agent,
        "company_code": company_code,
    }

    return job_id


def run_job(job_id: str):
    """
    Execute queued embed job
    Writes to knowledge_base_{company_code} collection with KB-pipeline-compatible payload

    Called from FastAPI BackgroundTask
    Runs after HTTP response sent (non-blocking)
    """
    job = _pending.pop(job_id, None)
    if not job:
        return

    with _jobs_lock:
        _jobs[job_id] = "running"

    try:
        from .qdrant_service import get_qdrant_client
        from qdrant_client.models import PointStruct
        import uuid as uuid_lib

        agent = job.get("agent", "agent10")
        entry = job["entry"]
        action = job["action"]
        company_code = job.get("company_code", "")
        collection_name = f"knowledge_base_{company_code}" if company_code else "kb_layer1_knowledge_base"

        # Get Qdrant client
        client, mode = get_qdrant_client()

        _AGENT_TYPE_MAP = {
            "agent1": "table", "agent2": "column", "agent3": "join",
            "agent4": "constraint", "agent5": "metric", "agent6": "derived_logic",
            "agent7": "business_rule", "agent8": "role_mapping", "agent9": "flow",
            "agent10": "kpi",
        }

        if action == "upsert":
            payload = entry.copy()
            # Fields required by kb_adapter filters
            payload["sourceagent"] = agent
            payload["type"] = _AGENT_TYPE_MAP.get(agent, "kpi")
            payload["status"] = "accepted"
            payload["company_code"] = company_code

            # ── tables array normalization (kb_adapter filters use "tables" array) ──
            if not payload.get("tables"):
                if payload.get("left_table") and payload.get("right_table"):
                    # agent3 joins
                    payload["tables"] = [payload["left_table"], payload["right_table"]]
                elif payload.get("affected_tables"):
                    t = payload["affected_tables"]
                    payload["tables"] = t if isinstance(t, list) else ([t] if t else [])
                elif payload.get("referenced_tables"):
                    t = payload["referenced_tables"]
                    payload["tables"] = t if isinstance(t, list) else ([t] if t else [])
                elif payload.get("table"):
                    payload["tables"] = [payload["table"]]
                else:
                    payload["tables"] = []

            # ── columns array normalization ──
            if not payload.get("columns") and payload.get("column"):
                payload["columns"] = [payload["column"]]

            # ── structureddata: mirror flat fields so kb_adapter sd.get() path works ──
            # kb_adapter reads sd.get("sql_fragment"), sd.get("metric_name") etc. first.
            # Without structureddata those fall through to payload.get() fallback, but
            # some fields (e.g. sql_fragment vs bound) have different names — adding
            # structureddata ensures the primary read path always succeeds.
            _NOISE_KEYS = {
                "id", "embedding_text", "embed_status", "created_at", "updated_at",
                "deleted_at", "created_by", "updated_by", "deleted_by",
                "sourceagent", "type", "status", "company_code",
            }
            payload["structureddata"] = {
                k: v for k, v in entry.items() if k not in _NOISE_KEYS and v is not None
            }

            # Generate embeddings
            embedding_text = entry.get("embedding_text", "")
            if embedding_text:
                dense_vector = qdrant_service._generate_dense_vector(embedding_text)
                sparse_vector = qdrant_service._generate_sparse_vector(embedding_text)
            else:
                from qdrant_client.models import SparseVector as _SV
                dense_vector = [0.0] * 768
                sparse_vector = _SV(indices=[], values=[])

            # Deterministic int ID: agent_number * 1000000 + record_number
            agent_num = int(agent.replace("agent", ""))
            record_num = int(entry['id'].split("-")[1])
            deterministic_id = agent_num * 1000000 + record_num

            point = PointStruct(
                id=deterministic_id,
                vector={"dense": dense_vector, "sparse": sparse_vector},
                payload=payload
            )

            client.upsert(collection_name=collection_name, points=[point])
            print(f"[EMBED] ✓ {entry['id']} ({payload['type']}) → {collection_name}")

            # Auto-ensure an agent1 (type=table) record exists for every referenced table.
            # Without it, the NL-SQL grounder cannot find the table and all KB data for it
            # (metrics, joins, derived_logic) is silently skipped.
            if agent != "agent1" and payload.get("tables"):
                import hashlib as _hl
                from qdrant_client.models import Filter as _Flt, FieldCondition as _FldC, MatchValue as _MVal, MatchAny as _MAny
                for _tbl in payload["tables"]:
                    if not _tbl:
                        continue
                    try:
                        _ex, _ = client.scroll(
                            collection_name=collection_name,
                            scroll_filter=_Flt(must=[
                                _FldC(key="company_code", match=_MVal(value=company_code)),
                                _FldC(key="type", match=_MVal(value="table")),
                                _FldC(key="status", match=_MVal(value="accepted")),
                                _FldC(key="tables", match=_MAny(any=[_tbl])),
                            ]),
                            limit=1,
                            with_payload=False,
                        )
                        if _ex:
                            continue
                        _emb = f"{_tbl} table. Auto-generated table profile for grounding."
                        try:
                            _dvec = qdrant_service._generate_dense_vector(_emb)
                            _svec = qdrant_service._generate_sparse_vector(_emb)
                        except Exception:
                            from qdrant_client.models import SparseVector as _SV
                            _dvec = [0.0] * 768
                            _svec = _SV(indices=[], values=[])
                        _h = int(_hl.md5(f"{company_code}_{_tbl}".encode()).hexdigest()[:8], 16)
                        _auto_id = 1_000_000 + (_h % 900_000) + 100_000
                        client.upsert(
                            collection_name=collection_name,
                            points=[PointStruct(
                                id=_auto_id,
                                vector={"dense": _dvec, "sparse": _svec},
                                payload={
                                    "sourceagent": "agent1", "type": "table",
                                    "status": "accepted", "company_code": company_code,
                                    "embedding_text": _emb, "confidence": 0.7,
                                    "tables": [_tbl],
                                    "structureddata": {
                                        "tablename": _tbl, "table_name": _tbl,
                                        "business_purpose": f"Auto-generated table profile for {_tbl}.",
                                        "table_type": "unknown",
                                    },
                                },
                            )],
                        )
                        print(f"[EMBED] ✓ Auto-created agent1 table record for {_tbl!r} (id={_auto_id})")
                    except Exception as _ae:
                        print(f"[EMBED] ⚠ Auto-agent1 for {_tbl!r} failed: {_ae}")

        elif action == "delete":
            print(f"[EMBED] Delete not implemented for {collection_name}")
            pass

        with _jobs_lock:
            _jobs[job_id] = "done"

    except Exception as e:
        print(f"[EMBED] Job {job_id} failed: {e}")
        import traceback
        traceback.print_exc()
        with _jobs_lock:
            _jobs[job_id] = "error"


def get_status() -> dict:
    """
    Get embedding queue status

    Returns:
        {"running": bool, "active_jobs": int, "pending_jobs": int}
    """
    with _jobs_lock:
        running = sum(1 for v in _jobs.values() if v == "running")
        pending = sum(1 for v in _jobs.values() if v == "pending")

    return {
        "running": running > 0 or pending > 0,
        "active_jobs": running,
        "pending_jobs": pending
    }


def get_job_status(job_id: str) -> str:
    """
    Get status of specific job

    Returns:
        "pending" | "running" | "done" | "error"
    """
    with _jobs_lock:
        return _jobs.get(job_id, "done")


def check_qdrant_health() -> tuple[bool, str]:
    """
    Check Qdrant connection health

    Returns:
        (is_healthy, message)
    """
    return qdrant_service.health_check()


# ── Legacy compatibility shims ────────────────────────────────────────────────
# For seed.py and direct calls

def sync_entry(entry: dict, agent: str = "agent10", company_code: str = ""):
    """
    Sync entry directly to Qdrant (blocking).

    Args:
        entry: Record data
        agent: Agent name
        company_code: Company code for target collection
    """
    from qdrant_service import get_qdrant_client
    from qdrant_client.models import PointStruct

    collection_name = f"knowledge_base_{company_code}" if company_code else "knowledge_base_default"

    # Get Qdrant client
    client, mode = get_qdrant_client()

    meta_fields = {"id", "embedding_text", "confidence", "embed_status", "created_at", "updated_at", "deleted_at", "agent"}
    structureddata = {k: v for k, v in entry.items() if k not in meta_fields}

    payload = {
        "id": entry.get("id"),
        "type": _AGENT_TO_KB_TYPE.get(agent, agent),
        "company_code": company_code,
        "sourceagent": agent,
        "confidence": entry.get("confidence", 0.75),
        "status": "accepted",
        "tags": [],
        "tables": [],
        "columns": [],
        "embedding_text": entry.get("embedding_text", ""),
        "structureddata": structureddata,
    }

    # Generate embeddings
    embedding_text = entry.get("embedding_text", "")
    if embedding_text:
        dense_vector = qdrant_service._generate_dense_vector(embedding_text)
    else:
        dense_vector = [0.0] * 768

    agent_num = int(agent.replace("agent", ""))
    record_num = int(entry['id'].split("-")[1])
    deterministic_id = agent_num * 1000000 + record_num

    point = PointStruct(
        id=deterministic_id,
        vector={"dense": dense_vector},
        payload=payload
    )

    client.upsert(
        collection_name=collection_name,
        points=[point]
    )


def delete_entry(entry_id: str, agent: str = "agent10"):
    """
    Delete entry from Qdrant (blocking)

    Args:
        entry_id: Record ID
        agent: Agent name
    """
    qdrant_service.delete_record(agent, entry_id)
