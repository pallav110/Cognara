# main.py - HITL Multi-Agent KB Manager Backend
# ─────────────────────────────────────────────────────────────────────────────
# FastAPI application entry point.
# Routes live in router.py. Schemas live in schemas.py.
# ─────────────────────────────────────────────────────────────────────────────

from datetime import datetime, timezone
from fastapi import FastAPI, Depends, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
import os
import sys
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from services.runtime_settings import get_gemini_api_key, refresh_runtime_settings_cache

from hitl_database import engine, get_db, Base
from hitl_models import KBActivityLog, Agent1Table, Agent2Column, Agent3Join, Agent4Constraint, Agent5Metric, \
    Agent6DerivedLogic, Agent7BusinessRule, Agent8RoleMapping, Agent9Flow, Agent10KPI
import embedding_service as emb
from router import router, AGENT_MODELS

# Create all database tables on startup
Base.metadata.create_all(bind=engine)

app = FastAPI(title="HITL Multi-Agent KB Manager")


@app.on_event("startup")
async def startup_event():
    try:
        from config.database import db_manager
        await db_manager.initialize_connection()
        await refresh_runtime_settings_cache()
    except Exception as e:
        print(f"[WARNING] Could not load runtime settings from DB: {e}")

    api_key = get_gemini_api_key()
    if api_key:
        print("[INFO] Gemini API key loaded from runtime settings")
    else:
        print("[WARNING] GEMINI_API_KEY not found in runtime settings")


app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

FRONTEND_DIR = os.path.join(os.path.dirname(__file__), "..", "frontend")
FRONTEND_FILE = os.path.join(FRONTEND_DIR, "index.html")


@app.get("/", include_in_schema=False)
def serve_index():
    if not os.path.exists(FRONTEND_FILE):
        from fastapi import HTTPException
        raise HTTPException(status_code=500, detail=f"Frontend file not found at {FRONTEND_FILE}")
    return FileResponse(FRONTEND_FILE)


# ── Health & Status ───────────────────────────────────────────────────────────

@app.get("/hitl/health")
def health_check():
    qdrant_ok, qdrant_msg = emb.check_qdrant_health()
    return {"api": "ok", "qdrant": "ok" if qdrant_ok else "error", "qdrant_detail": qdrant_msg}


@app.get("/hitl/embed/status")
def embed_status():
    return emb.get_status()


@app.get("/hitl/activity")
def get_activity(limit: int = Query(50, ge=1, le=200), db: Session = Depends(get_db)):
    logs = db.query(KBActivityLog).order_by(KBActivityLog.timestamp.desc()).limit(limit).all()
    return [
        {"id": l.id, "action": l.action, "entry_id": l.entry_id, "entry_name": l.entry_name,
         "detail": l.detail, "edited_by": l.edited_by,
         "timestamp": l.timestamp.isoformat() + "Z" if l.timestamp else None}
        for l in logs
    ]


# ── Stats ─────────────────────────────────────────────────────────────────────

@app.get("/hitl/stats/agents")
def get_agent_stats(db: Session = Depends(get_db)):
    agent_display_names = {
        "agent1": "Tables", "agent2": "Columns", "agent3": "Joins",
        "agent4": "Constraints", "agent5": "Metrics", "agent6": "Derived Logic",
        "agent7": "Business Rules", "agent8": "Role Mappings", "agent9": "Flows",
        "agent10": "KPIs",
    }
    stats = {}
    for agent_name, model in AGENT_MODELS.items():
        total = db.query(model).count()
        active = db.query(model).filter(model.deleted_at == None).count()
        stats[agent_display_names.get(agent_name, agent_name)] = {
            "agent_id": agent_name, "total": total, "active": active, "deleted": total - active,
        }
    return {"timestamp": datetime.now(timezone.utc).isoformat() + "Z", "agents": stats,
            "total_records": sum(s["total"] for s in stats.values()),
            "total_active": sum(s["active"] for s in stats.values())}


@app.get("/hitl/stats/activity")
def get_activity_stats(db: Session = Depends(get_db)):
    total_actions = db.query(KBActivityLog).count()
    actions_by_type = {
        action_type: db.query(KBActivityLog).filter(KBActivityLog.action == action_type).count()
        for action_type in ["created", "updated", "deleted", "reverted", "imported", "synced"]
    }
    return {"total_actions": total_actions, "by_action_type": actions_by_type}


# ── Register routes ───────────────────────────────────────────────────────────
app.include_router(router, prefix="/hitl")
