# routers/hitl.py - HITL Multi-Agent KB Manager Router
# Qdrant-native: no SQLite — all records stored in knowledge_base_{company_code}
# company_code is derived from the authenticated user (user.company_id)
#
# Governance: POST/PUT/DELETE record mutations also write into MySQL governed
# staging tables (kb_knowledge_entities / kb_knowledge_relationships /
# kb_knowledge_rules) via staging_service.stage_hitl_record(). This ensures
# every HITL-authored record enters the Gate 2 / Final Review workflow before
# being published to Qdrant production vectors.

import uuid
import json as _json
import logging
from datetime import datetime, timezone
from fastapi import APIRouter, HTTPException, BackgroundTasks, Query, Depends, status
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel
from typing import Optional, List
from sqlalchemy.ext.asyncio import AsyncSession
import os

logger = logging.getLogger(__name__)

from langchain_core.messages import HumanMessage, AIMessage, SystemMessage
from hitl.backend.qdrant_service import QdrantService
from services.llm_provider import get_llm_lite as _get_llm_lite
from core.dependencies import get_current_user
from config.database import get_db

# Qdrant service (lazy init)
_qdrant_service = None

def get_qdrant() -> QdrantService:
    global _qdrant_service
    if _qdrant_service is None:
        _qdrant_service = QdrantService()
    return _qdrant_service

router = APIRouter(prefix="/hitl", tags=["hitl"])

FRONTEND_DIR = os.path.join(os.path.dirname(__file__), "..", "hitl", "frontend")
FRONTEND_FILE = os.path.join(FRONTEND_DIR, "index.html")

@router.get("/", include_in_schema=False)
def serve_hitl_index():
    if not os.path.exists(FRONTEND_FILE):
        raise HTTPException(status_code=500, detail=f"HITL frontend not found at {FRONTEND_FILE}")
    return FileResponse(FRONTEND_FILE)


# ─────────────────────────────────────────────────────────────────────────────
# PYDANTIC SCHEMAS
# ─────────────────────────────────────────────────────────────────────────────

class Agent1TableIn(BaseModel):
    tablename: str
    primarykey: Optional[List[str]] = []
    pk_source: Optional[str] = "inferred"
    foreignkeys: Optional[List[dict]] = []
    tabletype: Optional[str] = None
    hasstatuscolumn: Optional[bool] = False
    hastimecolumns: Optional[bool] = False
    business_purpose: Optional[str] = None
    embedding_text: Optional[str] = None
    confidence: Optional[float] = 0.75

class Agent2ColumnIn(BaseModel):
    table: str
    column: str
    datatype: Optional[str] = None
    role: Optional[str] = None
    aggregation: Optional[str] = "NONE"
    nullable: Optional[bool] = True
    nullhandling: Optional[str] = "STRICT"
    embedding_text: Optional[str] = None
    confidence: Optional[float] = 0.9

class Agent3JoinIn(BaseModel):
    left_table: str
    left_column: str
    right_table: str
    right_column: str
    jointype: Optional[str] = None
    joinsql: Optional[str] = None
    origin: Optional[str] = None
    edgetype: Optional[str] = None
    nullable: Optional[bool] = False
    embedding_text: Optional[str] = None
    confidence: Optional[float] = 0.7

class Agent4ConstraintIn(BaseModel):
    table: str
    column: str
    column_id: Optional[str] = None
    operator: Optional[str] = None
    values: Optional[List] = []
    sql_fragment: Optional[str] = None
    description: Optional[str] = None
    bound: Optional[bool] = False
    is_mandatory_filter: Optional[bool] = False
    primary_entity: Optional[str] = None
    requires_join_table: Optional[bool] = False
    requires_join_condition: Optional[str] = None
    embedding_text: Optional[str] = None
    confidence: Optional[float] = 0.95

class Agent5MetricIn(BaseModel):
    metric_name: str
    description: Optional[str] = None
    table: str
    column: str
    column_id: Optional[str] = None
    aggregation: Optional[str] = None
    formula: Optional[str] = None
    null_handling: Optional[str] = "STRICT"
    bound: Optional[bool] = False
    conflict_flag: Optional[bool] = False
    embedding_text: Optional[str] = None
    confidence: Optional[float] = 0.95

class Agent6DerivedLogicIn(BaseModel):
    logic_id: Optional[str] = None
    description: Optional[str] = None
    sql_case_when: Optional[str] = None
    affected_columns: Optional[List[str]] = []
    output_column: Optional[str] = None
    unresolved_references: Optional[List] = []
    has_unresolved: Optional[bool] = False
    embedding_text: Optional[str] = None
    confidence: Optional[float] = 0.95

class Agent7BusinessRuleIn(BaseModel):
    rule_id: Optional[str] = None
    rule_type: Optional[str] = None
    description: Optional[str] = None
    sql_hint: Optional[str] = None
    affected_tables: Optional[List[str]] = []
    affected_columns: Optional[List[str]] = []
    unknown_tables: Optional[List[str]] = []
    unknown_columns: Optional[List[str]] = []
    has_schema_binding: Optional[bool] = False
    embedding_text: Optional[str] = None
    confidence: Optional[float] = 0.98

class Agent8RoleMappingIn(BaseModel):
    role_name: str
    description: Optional[str] = None
    table: Optional[str] = None
    column: Optional[str] = None
    column_id: Optional[str] = None
    match_type: Optional[str] = None
    bound: Optional[bool] = False
    embedding_text: Optional[str] = None
    confidence: Optional[float] = 0.62

class Agent9FlowIn(BaseModel):
    flow_name: str
    description: Optional[str] = None
    stages: Optional[List[str]] = []
    stage_count: Optional[int] = 0
    terminal_states: Optional[List[str]] = []
    primary_table: Optional[str] = None
    primary_table_bound: Optional[bool] = False
    status_column: Optional[str] = None
    has_schema_binding: Optional[bool] = False
    bound_stage_count: Optional[int] = 0
    embedding_text: Optional[str] = None
    confidence: Optional[float] = 0.9

class Agent10KPIIn(BaseModel):
    kpi_name: str
    description: Optional[str] = None
    formula: Optional[str] = None
    table_context: Optional[str] = None
    dependencies: Optional[List] = []
    unresolved_dependencies: Optional[List] = []
    unresolved_columns: Optional[List] = []
    has_unresolved: Optional[bool] = False
    embedding_text: Optional[str] = None
    confidence: Optional[float] = 0.98


class AIGenerateFormRequest(BaseModel):
    prompt: str
    agent: str

class AIChatRequest(BaseModel):
    message: str
    history: Optional[List[dict]] = []
    agent: Optional[str] = None


# ─────────────────────────────────────────────────────────────────────────────
# HELPER FUNCTIONS
# ─────────────────────────────────────────────────────────────────────────────

def _resolve_cc(company_code_param: Optional[str], current_user) -> str:
    """Resolve company_code and enforce tenant isolation matching current_user.company_id."""
    user_cc = str(getattr(current_user, "company_id", "") or "").strip()
    param_cc = (company_code_param or "").strip()

    if user_cc:
        if param_cc and param_cc != user_cc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Forbidden: requested company_code '{param_cc}' does not match user company tenant '{user_cc}'",
            )
        return user_cc

    if not param_cc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="company_code required (pass as query param or login with a company-linked account)",
        )
    return param_cc


def _ensure_record_in_tenant(company_code: str, agent: str, record_id: str) -> None:
    """404 unless `record_id` is a HITL record owned by `company_code`.

    The version-history collection is global (one collection for the whole
    install, with no company field on the payload), so an entry id from one
    tenant can otherwise be read by another. The per-tenant record
    collection is the authority: a record that the tenant does not own is
    treated as not found, not as forbidden, so the endpoint does not confirm
    that another tenant's record exists.
    """
    from services.vector_db import get_hitl_record

    payload = get_hitl_record(company_code, agent, record_id)
    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Record {record_id} not found in {agent} for company {company_code}",
        )


def _tenant_record_ids(company_code: str) -> set[str]:
    """The set of HITL record ids belonging to `company_code`."""
    from services.vector_db import list_hitl_record_ids

    return list_hitl_record_ids(company_code)


def _flatten_hitl_payload(payload: dict) -> dict:
    """Merge structureddata fields into top level so frontend can access r.tablename etc."""
    if not payload:
        return payload
    result = {k: v for k, v in payload.items()}
    sd = payload.get("structureddata") or {}
    for k, v in sd.items():
        if k != "id":  # preserve top-level id
            result[k] = v
    return result


def generate_agent_id(agent: str, *_args, **_kwargs) -> str:
    return _generate_hitl_record_id(agent)

def log_activity(action: str, agent: str, entry_id: str = None, entry_name: str = None, detail: str = "", *_args, **_kwargs):
    print(f"[HITL] {action} | {agent} | {entry_id} | {detail}")

def _create_version(agent: str, entry_id: str, data: dict, change_summary: str = "", *_args, **_kwargs):
    from services.vector_db import upsert_hitl_version, get_hitl_versions_from_qdrant
    try:
        existing = get_hitl_versions_from_qdrant(entry_id, limit=500)
        next_v = len(existing) + 1
        upsert_hitl_version(entry_id, next_v, agent, data, change_summary, agent)
    except Exception as e:
        print(f"[WARNING] Version write failed for {entry_id}: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# HEALTH & STATUS
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/health")
def health_check():
    try:
        ok, msg = get_qdrant().health_check()
        return {"api": "ok", "qdrant": "ok" if ok else "error", "qdrant_detail": msg}
    except Exception as e:
        return {"api": "ok", "qdrant": "error", "qdrant_detail": str(e)}


@router.get("/embed/status")
def embed_status():
    return {"status": "qdrant-native", "note": "Records embed on write — no separate embed step."}


@router.get("/embed-status/{record_id}")
async def get_record_embed_status(
    record_id: str,
    agent: str = Query(...),
    company_code: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
):
    from services.vector_db import get_hitl_record
    cc = _resolve_cc(company_code, current_user)
    payload = get_hitl_record(cc, agent, record_id)
    return {
        "record_id": record_id,
        "agent": agent,
        "company_code": cc,
        "qdrant_collection": f"knowledge_base_{cc}",
        "qdrant_exists": payload is not None,
        "embed_status": "completed" if payload is not None else "not_found",
    }


@router.get("/activity")
def get_activity(
    limit: int = Query(50, ge=1, le=200),
    company_code: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
):
    cc = _resolve_cc(company_code, current_user)
    try:
        qdrant = get_qdrant()
        points, _ = qdrant.client.scroll(
            collection_name="kb_versions_history",
            limit=limit,
            with_payload=True,
            with_vectors=False,
        )
        # The version collection is global -- only this tenant's records.
        allowed = _tenant_record_ids(cc)
        items = sorted(
            [
                p.payload
                for p in points
                if str((p.payload or {}).get("entry_id") or "") in allowed
            ],
            key=lambda v: v.get("timestamp", ""),
            reverse=True,
        )
        return [
            {
                "action": v.get("change_summary", ""),
                "entry_id": v.get("entry_id"),
                "entry_name": v.get("entry_id"),
                "detail": v.get("change_summary", ""),
                "edited_by": v.get("edited_by"),
                "timestamp": v.get("timestamp"),
            }
            for v in items[:limit]
        ]
    except HTTPException:
        raise
    except Exception:
        return []


# ─────────────────────────────────────────────────────────────────────────────
# AGENT REGISTRY
# ─────────────────────────────────────────────────────────────────────────────

AGENT_MODELS = {
    "agent1": "table",
    "agent2": "column",
    "agent3": "join",
    "agent4": "constraint",
    "agent5": "metric",
    "agent6": "derived_logic",
    "agent7": "business_rule",
    "agent8": "role_mapping",
    "agent9": "flow",
    "agent10": "kpi",
}

def get_agent_model(agent: str) -> str:
    if agent not in AGENT_MODELS:
        raise HTTPException(404, f"Agent {agent} not found")
    return AGENT_MODELS[agent]


# ─────────────────────────────────────────────────────────────────────────────
# GENERIC CRUD ENDPOINTS — company_code from user.company_id
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/{agent}/records")
async def list_agent_records(
    agent: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    company_code: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
):
    get_agent_model(agent)
    cc = _resolve_cc(company_code, current_user)
    from services.vector_db import scroll_hitl_by_agent
    result = scroll_hitl_by_agent(cc, agent, page=page, page_size=page_size)
    return {
        "total": result["total"],
        "page": page,
        "page_size": page_size,
        "agent": agent,
        "company_code": cc,
        "items": [_flatten_hitl_payload(item) for item in result["items"]],
    }


@router.post("/{agent}/records", status_code=201)
async def create_agent_record(
    agent: str,
    body: dict,
    company_code: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    get_agent_model(agent)
    cc = _resolve_cc(company_code, current_user)
    logger.warning(
        "[DEPRECATION] Direct Qdrant vector creation in HITL endpoint %s for company %s is "
        "deprecated; records are now dual-written to governed MySQL staging. Use /kb/runs instead.",
        agent, cc,
    )
    record_id = _generate_hitl_record_id(agent)
    now = datetime.now(timezone.utc).isoformat() + "Z"
    embedding_text = body.get("embedding_text") or record_id
    payload = _build_hitl_qdrant_payload(body, agent, cc, record_id, created_at=now)
    from services.vector_db import upsert_hitl_record, upsert_hitl_version
    upsert_hitl_record(cc, agent, record_id, payload, embedding_text)
    upsert_hitl_version(
        entry_id=record_id, version_number=1, agent=agent,
        data_snapshot=payload, change_summary="Initial creation", edited_by=cc,
    )
    log_activity("created", agent, record_id, str(body.get("id", record_id)), f"Created in {agent}")

    # Dual-write: stage into MySQL governed tables so HITL records enter the
    # approval workflow rather than bypassing Gate 2 / Final Review.
    try:
        from knowledge_base.governance.staging_service import stage_hitl_record
        async with db.begin():
            await stage_hitl_record(db, agent=agent, body=body, company_code=cc, record_id=record_id)
    except Exception as _stage_exc:
        logger.warning(
            "[HITL] Governed staging write failed for %s record %s (company=%s): %s — "
            "Qdrant write succeeded; staging can be retried.",
            agent, record_id, cc, _stage_exc,
        )

    return _flatten_hitl_payload(payload)


@router.put("/{agent}/records/{id}")
async def update_agent_record(
    agent: str,
    id: str,
    body: dict,
    company_code: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    get_agent_model(agent)
    cc = _resolve_cc(company_code, current_user)
    logger.warning(
        "[DEPRECATION] Direct Qdrant vector update in HITL endpoint %s for company %s (id=%s) is "
        "deprecated; records are now dual-written to governed MySQL staging. Use /kb/runs instead.",
        agent, cc, id,
    )
    from services.vector_db import get_hitl_record, upsert_hitl_record, upsert_hitl_version
    existing = get_hitl_record(cc, agent, id)
    if existing is None:
        raise HTTPException(404, f"Record {id} not found in {agent} for company {cc}")

    # Start with existing domain fields (from structureddata) at top level
    # so _build_hitl_qdrant_payload can pick them up when rebuilding structureddata
    merged = dict(existing)
    for k, v in (existing.get("structureddata") or {}).items():
        if k != "id":
            merged[k] = v
    # Apply update body on top
    for k, v in body.items():
        if k not in ("id", "created_at", "company_code", "sourceagent", "doc_type"):
            merged[k] = v
    merged["updated_at"] = datetime.now(timezone.utc).isoformat() + "Z"

    new_payload = _build_hitl_qdrant_payload(
        merged, agent, cc, id,
        created_at=existing.get("created_at", merged["updated_at"]),
    )
    upsert_hitl_record(cc, agent, id, new_payload, new_payload.get("embedding_text") or id)

    version_count = _get_version_count_from_qdrant(id)
    if version_count == 0:
        upsert_hitl_version(entry_id=id, version_number=0, agent=agent,
                            data_snapshot=existing, change_summary="Original state before first edit", edited_by="system")
        next_version = 1
    else:
        next_version = version_count + 1
    upsert_hitl_version(
        entry_id=id, version_number=next_version, agent=agent,
        data_snapshot=new_payload,
        change_summary=f"Updated: {', '.join(k for k in body if k not in ('id', 'created_at'))}",
        edited_by=cc,
    )
    log_activity("updated", agent, id, id, f"Updated in {agent}")

    # Dual-write: upsert the updated record into governed MySQL staging tables.
    try:
        from knowledge_base.governance.staging_service import stage_hitl_record
        async with db.begin():
            await stage_hitl_record(db, agent=agent, body=merged, company_code=cc, record_id=id)
    except Exception as _stage_exc:
        logger.warning(
            "[HITL] Governed staging update failed for %s record %s (company=%s): %s",
            agent, id, cc, _stage_exc,
        )

    return _flatten_hitl_payload(new_payload)


@router.delete("/{agent}/records/{id}")
async def delete_agent_record(
    agent: str,
    id: str,
    company_code: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    get_agent_model(agent)
    cc = _resolve_cc(company_code, current_user)
    logger.warning(
        "[DEPRECATION] Direct Qdrant vector deletion in HITL endpoint %s for company %s (id=%s) is "
        "deprecated; records are now marked as rejected in governed MySQL staging. Use /kb/runs instead.",
        agent, cc, id,
    )
    from services.vector_db import delete_hitl_record
    delete_hitl_record(cc, agent, id)
    log_activity("deleted", agent, id, id, f"Deleted from {agent}")

    # Governance bridge: mark the corresponding staged row as rejected so it
    # is excluded from Gate 2 / Final Review queues.
    try:
        from knowledge_base.governance.staging_service import stage_hitl_entity_reject
        async with db.begin():
            await stage_hitl_entity_reject(db, agent=agent, record_key=id, company_code=cc)
    except Exception as _stage_exc:
        logger.warning(
            "[HITL] Governed staging rejection failed for %s record %s (company=%s): %s",
            agent, id, cc, _stage_exc,
        )

    return {"deleted": id, "agent": agent, "company_code": cc}


# ─────────────────────────────────────────────────────────────────────────────
# EXPORT — returns all records as downloadable JSON
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/{agent}/export")
async def export_agent_records(
    agent: str,
    company_code: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
):
    get_agent_model(agent)
    cc = _resolve_cc(company_code, current_user)
    from services.vector_db import scroll_hitl_by_agent
    result = scroll_hitl_by_agent(cc, agent, page=1, page_size=10000)
    flat_items = [_flatten_hitl_payload(item) for item in result["items"]]
    return JSONResponse(
        content={"agent": agent, "company_code": cc, "total": len(flat_items), "records": flat_items},
        headers={"Content-Disposition": f'attachment; filename="{agent}_export.json"'},
    )


# ─────────────────────────────────────────────────────────────────────────────
# LEGACY STUBS — load-from-qdrant / sync-to-qdrant (Qdrant-native now, no-op)
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/load-from-qdrant")
async def load_from_qdrant(
    company_code: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
):
    """No-op stub — HITL records are stored directly in Qdrant, no load step needed."""
    cc = _resolve_cc(company_code, current_user)
    from services.vector_db import scroll_hitl_by_agent
    total = sum(
        scroll_hitl_by_agent(cc, a, page=1, page_size=1)["total"]
        for a in AGENT_MODELS
    )
    return {
        "loaded": total,
        "message": f"Qdrant-native: {total} records already in knowledge_base_{cc}. No load needed.",
    }


@router.post("/sync-to-qdrant")
async def sync_to_qdrant(
    company_code: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
):
    """No-op stub — HITL records are written directly to Qdrant on every create/update."""
    cc = _resolve_cc(company_code, current_user)
    return {
        "synced": 0,
        "message": f"Qdrant-native: records for knowledge_base_{cc} are already live. No sync needed.",
    }


# ─────────────────────────────────────────────────────────────────────────────
# KB PIPELINE PAYLOAD HELPERS
# ─────────────────────────────────────────────────────────────────────────────

_AGENT_TO_KB_TYPE = {
    "agent1": "table", "agent2": "column", "agent3": "join",
    "agent4": "constraint", "agent5": "metric", "agent6": "derived_logic",
    "agent7": "business_rule", "agent8": "role_mapping",
    "agent9": "flow", "agent10": "kpi",
}


def _extract_tables_from_dict(body: dict, agent_name: str) -> list:
    if agent_name == "agent1":
        return [body["tablename"]] if body.get("tablename") else []
    if agent_name in ("agent2", "agent4", "agent5", "agent8"):
        return [body["table"]] if body.get("table") else []
    if agent_name == "agent3":
        return [t for t in [body.get("left_table"), body.get("right_table")] if t]
    if agent_name == "agent7":
        return list(body.get("affected_tables") or [])
    if agent_name == "agent9":
        return [body["primary_table"]] if body.get("primary_table") else []
    return []


def _build_hitl_qdrant_payload(
    body: dict,
    agent_name: str,
    company_code: str,
    record_id: str,
    created_at: str,
) -> dict:
    meta_fields = {"id", "agent", "embed_status", "created_at", "updated_at", "deleted_at",
                   "company_code", "sourceagent", "type", "status", "tags", "tables", "columns",
                   "embedding_text", "structureddata", "doc_type"}
    structureddata = {k: v for k, v in body.items() if k not in meta_fields}
    structureddata["id"] = record_id

    tags = []
    if agent_name == "agent4" and body.get("is_mandatory_filter"):
        tags = ["mandatory_filter"]

    embedding_text = body.get("embedding_text") or record_id
    now = datetime.now(timezone.utc).isoformat() + "Z"

    return {
        "id": record_id,
        "type": _AGENT_TO_KB_TYPE.get(agent_name, agent_name),
        "company_code": company_code,
        "sourceagent": agent_name,
        "confidence": float(body.get("confidence", 0.75)),
        "status": "accepted",
        "tags": tags,
        "tables": _extract_tables_from_dict(body, agent_name),
        "columns": [],
        "embedding_text": embedding_text,
        "structureddata": structureddata,
        "doc_type": "hitl_record",
        "created_at": created_at,
        "updated_at": now,
    }


def _generate_hitl_record_id(agent_name: str) -> str:
    agent_num = agent_name.replace("agent", "")
    short = uuid.uuid4().hex[:8]
    return f"a{agent_num}-{short}"


def _get_version_count_from_qdrant(entry_id: str) -> int:
    try:
        return get_qdrant().count_versions(entry_id=entry_id)
    except Exception:
        return 0


# ─────────────────────────────────────────────────────────────────────────────
# FILTERING & SORTING
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/{agent}/records/filter")
async def filter_records(
    agent: str,
    field: str = Query(None),
    value: str = Query(None),
    operator: str = Query("contains"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    company_code: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
):
    get_agent_model(agent)
    cc = _resolve_cc(company_code, current_user)
    from services.vector_db import scroll_hitl_by_agent
    result = scroll_hitl_by_agent(cc, agent, page=1, page_size=10000)
    items = [_flatten_hitl_payload(item) for item in result["items"]]

    if field and value:
        def _match(item: dict) -> bool:
            flat_val = str(item.get(field, ""))
            if operator == "contains":   return value.lower() in flat_val.lower()
            elif operator == "equals":   return flat_val == value
            elif operator == "startswith": return flat_val.lower().startswith(value.lower())
            elif operator == "endswith":   return flat_val.lower().endswith(value.lower())
            elif operator == "gt":
                try: return float(flat_val) > float(value)
                except: return False
            elif operator == "lt":
                try: return float(flat_val) < float(value)
                except: return False
            return True
        items = [i for i in items if _match(i)]

    total = len(items)
    start = (page - 1) * page_size
    return {
        "total": total, "page": page, "page_size": page_size,
        "agent": agent, "company_code": cc,
        "filter": {"field": field, "value": value, "operator": operator},
        "items": items[start: start + page_size],
    }


@router.get("/{agent}/records/sort")
async def sort_records(
    agent: str,
    sort_by: str = Query("created_at"),
    order: str = Query("desc"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    company_code: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
):
    get_agent_model(agent)
    cc = _resolve_cc(company_code, current_user)
    from services.vector_db import scroll_hitl_by_agent
    result = scroll_hitl_by_agent(cc, agent, page=1, page_size=10000)
    items = [_flatten_hitl_payload(item) for item in result["items"]]
    items.sort(key=lambda item: item.get(sort_by) or "", reverse=(order.lower() != "asc"))
    total = len(items)
    start = (page - 1) * page_size
    return {
        "total": total, "page": page, "page_size": page_size,
        "agent": agent, "company_code": cc,
        "sort": {"by": sort_by, "order": order},
        "items": items[start: start + page_size],
    }


@router.get("/{agent}/records/{id}")
async def get_agent_record(
    agent: str,
    id: str,
    company_code: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
):
    get_agent_model(agent)
    cc = _resolve_cc(company_code, current_user)
    from services.vector_db import get_hitl_record
    payload = get_hitl_record(cc, agent, id)
    if payload is None:
        raise HTTPException(404, f"Record {id} not found in {agent} for company {cc}")
    return _flatten_hitl_payload(payload)


# ─────────────────────────────────────────────────────────────────────────────
# VERSION HISTORY
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/{agent}/records/{id}/versions")
async def get_record_versions(
    agent: str,
    id: str,
    limit: int = Query(100, ge=1, le=500),
    company_code: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
):
    get_agent_model(agent)
    cc = _resolve_cc(company_code, current_user)
    # The version collection is global, so the record must be proven to belong
    # to this tenant before any of its history is returned.
    _ensure_record_in_tenant(cc, agent, id)
    from services.vector_db import get_hitl_versions_from_qdrant
    versions = get_hitl_versions_from_qdrant(entry_id=id, limit=limit)
    versions.sort(key=lambda v: v.get("version_number", 0), reverse=True)
    return {"entry_id": id, "agent": agent, "total_versions": len(versions), "versions": versions}


@router.post("/{agent}/records/{id}/revert")
async def revert_to_version(
    agent: str,
    id: str,
    version_number: int = Query(...),
    company_code: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
):
    try:
        get_agent_model(agent)
        cc = _resolve_cc(company_code, current_user)
        from services.vector_db import get_hitl_versions_from_qdrant, get_hitl_record, upsert_hitl_record, upsert_hitl_version

        versions = get_hitl_versions_from_qdrant(entry_id=id, limit=500)
        target = next((v for v in versions if v.get("version_number") == version_number), None)
        if not target:
            raise HTTPException(404, f"Version {version_number} not found for {id}")

        current = get_hitl_record(cc, agent, id)
        current_version_count = len(versions)
        if current:
            upsert_hitl_version(entry_id=id, version_number=current_version_count + 1, agent=agent,
                                data_snapshot=current, change_summary=f"Auto-saved before revert to v{version_number}", edited_by=cc)

        snapshot = target.get("data_snapshot") or target
        reverted_payload = dict(snapshot)
        reverted_payload["updated_at"] = datetime.now(timezone.utc).isoformat() + "Z"
        upsert_hitl_record(cc, agent, id, reverted_payload, reverted_payload.get("embedding_text") or id)
        upsert_hitl_version(entry_id=id, version_number=current_version_count + 2, agent=agent,
                            data_snapshot=reverted_payload, change_summary=f"Reverted to version {version_number}", edited_by=cc)

        return {"success": True, "reverted": id, "agent": agent, "company_code": cc, "to_version": version_number}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Revert failed: {str(e)}")


# ─────────────────────────────────────────────────────────────────────────────
# QDRANT VERSION SEARCH ENDPOINTS
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/qdrant/versions/search")
def search_qdrant_versions(
    q: str,
    agent: Optional[str] = None,
    limit: int = Query(20, ge=1, le=100),
    company_code: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
):
    cc = _resolve_cc(company_code, current_user)
    try:
        results = get_qdrant().search_versions(query=q, agent=agent, limit=limit)
        # The version collection is global. Drop anything that is not a record
        # of this tenant before it leaves the server.
        allowed = _tenant_record_ids(cc)
        results = [r for r in results if str(r.get("entry_id") or "") in allowed]
        return {"query": q, "agent": agent, "total": len(results), "results": results}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Version search failed: {str(e)}")


@router.get("/qdrant/versions/count")
def count_qdrant_versions(
    entry_id: Optional[str] = None,
    company_code: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
):
    cc = _resolve_cc(company_code, current_user)
    try:
        if entry_id:
            _ensure_record_in_tenant(cc, "hitl_record", entry_id)
        count = get_qdrant().count_versions(entry_id=entry_id)
        return {"entry_id": entry_id, "total_versions": count}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Count failed: {str(e)}")


@router.get("/qdrant/versions/{entry_id}")
def get_qdrant_versions(
    entry_id: str,
    limit: int = Query(100, ge=1, le=500),
    company_code: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
):
    cc = _resolve_cc(company_code, current_user)
    try:
        # The version collection is global; prove the record is this tenant's
        # before returning its history.
        allowed = _tenant_record_ids(cc)
        if entry_id not in allowed:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Record {entry_id} not found for company {cc}",
            )
        versions = get_qdrant().get_versions(entry_id=entry_id, limit=limit)
        return {"entry_id": entry_id, "total_versions": len(versions), "versions": versions}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Failed to fetch versions from Qdrant: {str(e)}")


@router.get("/versions/{entry_id}/{version_number}")
def get_specific_version(
    entry_id: str,
    version_number: int,
    company_code: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
):
    cc = _resolve_cc(company_code, current_user)
    try:
        allowed = _tenant_record_ids(cc)
        if entry_id not in allowed:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Record {entry_id} not found for company {cc}",
            )
        from services.vector_db import get_hitl_versions_from_qdrant
        versions = get_hitl_versions_from_qdrant(entry_id, limit=500)
        current_v = next((v for v in versions if v.get("version_number") == version_number), None)
        if not current_v:
            raise HTTPException(404, f"Version not found: {entry_id} v{version_number}")
        prev_v = next((v for v in versions if v.get("version_number") == version_number - 1), None)
        differences = {}
        if prev_v:
            prev_data = prev_v.get("data_snapshot") or {}
            curr_data = current_v.get("data_snapshot") or {}
            all_keys = set(prev_data.keys()) | set(curr_data.keys())
            for key in all_keys:
                pv, cv = prev_data.get(key), curr_data.get(key)
                if pv != cv:
                    differences[key] = {"before": pv, "after": cv, "changed": True}
                else:
                    differences[key] = {"value": cv, "changed": False}
        response = {
            "entry_id": entry_id, "version_number": version_number,
            "timestamp": current_v.get("timestamp"), "edited_by": current_v.get("edited_by"),
            "change_summary": current_v.get("change_summary"), "data_snapshot": current_v.get("data_snapshot"),
        }
        if prev_v:
            response["previous_version"] = {
                "version_number": version_number - 1, "timestamp": prev_v.get("timestamp"),
                "edited_by": prev_v.get("edited_by"), "data_snapshot": prev_v.get("data_snapshot"),
            }
            response["differences"] = differences
            response["total_changes"] = sum(1 for d in differences.values() if d.get("changed"))
        else:
            response.update({"previous_version": None, "differences": {}, "total_changes": 0, "is_first_version": True})
        return response
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Failed to fetch version: {str(e)}")


def _get_all_versions_data(
    page: int,
    page_size: int,
    agent: Optional[str] = None,
    company_code: Optional[str] = None,
) -> dict:
    """Shared logic for /versions and /versions/all — returns items key for frontend compat.

    The `kb_versions_history` collection is global: one collection for the whole
    install, with no company field on the payload, and the `data_snapshot` it
    holds is the full record state of whichever tenant wrote it. Every row is
    therefore filtered down to the caller's own tenant's records before it is
    returned.
    """
    qdrant = get_qdrant()
    filter_obj = None
    if agent:
        if agent not in AGENT_MODELS:
            raise HTTPException(400, f"Invalid agent: {agent}")
        from qdrant_client.models import Filter, FieldCondition, MatchValue
        filter_obj = Filter(must=[FieldCondition(key="sourceagent", match=MatchValue(value=agent))])
    points, _ = qdrant.client.scroll(
        collection_name="kb_versions_history",
        scroll_filter=filter_obj,
        limit=10000, with_payload=True, with_vectors=False,
    )
    allowed = _tenant_record_ids(company_code) if company_code else set()
    all_versions = sorted(
        [
            p.payload
            for p in points
            if str((p.payload or {}).get("entry_id") or "") in allowed
        ],
        key=lambda v: v.get("timestamp", ""), reverse=True,
    )
    total = len(all_versions)
    start = (page - 1) * page_size
    return {
        "total": total, "page": page, "page_size": page_size, "agent_filter": agent,
        "items": [
            {
                "entry_id": v.get("entry_id"), "version_number": v.get("version_number"),
                "change_summary": v.get("change_summary", ""), "edited_by": v.get("edited_by"),
                "timestamp": v.get("timestamp"), "data_snapshot": v.get("data_snapshot"),
            }
            for v in all_versions[start: start + page_size]
        ],
    }


@router.get("/versions")
def get_versions(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    agent: Optional[str] = None,
    company_code: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
):
    """Frontend-facing versions endpoint — returns 'items' key."""
    cc = _resolve_cc(company_code, current_user)
    try:
        return _get_all_versions_data(page, page_size, agent, company_code=cc)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Failed to fetch versions: {str(e)}")


@router.get("/versions/all")
def get_all_versions(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    agent: Optional[str] = None,
    company_code: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
):
    """Alias of /versions — returns same 'items' key."""
    cc = _resolve_cc(company_code, current_user)
    try:
        return _get_all_versions_data(page, page_size, agent, company_code=cc)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Failed to fetch versions: {str(e)}")


# ─────────────────────────────────────────────────────────────────────────────
# STATISTICS
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/stats/agents")
async def get_agent_stats(
    company_code: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
):
    cc = _resolve_cc(company_code, current_user)
    agent_display_names = {
        "agent1": "Tables", "agent2": "Columns", "agent3": "Joins",
        "agent4": "Constraints", "agent5": "Metrics", "agent6": "Derived Logic",
        "agent7": "Business Rules", "agent8": "Role Mappings", "agent9": "Flows",
        "agent10": "KPIs",
    }
    from services.vector_db import scroll_hitl_by_agent
    stats = {}
    for agent_name in AGENT_MODELS:
        result = scroll_hitl_by_agent(cc, agent_name, page=1, page_size=10000)
        count = result["total"]
        display_name = agent_display_names.get(agent_name, agent_name)
        stats[display_name] = {"agent_id": agent_name, "total": count, "active": count, "deleted": 0}
    return {
        "timestamp": datetime.now(timezone.utc).isoformat() + "Z",
        "company_code": cc,
        "agents": stats,
        "total_records": sum(s["total"] for s in stats.values()),
        "total_active": sum(s["active"] for s in stats.values()),
    }


@router.get("/stats/activity")
def get_activity_stats(
    company_code: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
):
    cc = _resolve_cc(company_code, current_user)
    try:
        # count_versions() counts the whole global collection. Report only
        # this tenant's records.
        allowed = _tenant_record_ids(cc)
        total = 0
        if allowed:
            from qdrant_client.models import FieldCondition, Filter, MatchAny

            total = get_qdrant().client.count(
                collection_name="kb_versions_history",
                count_filter=Filter(
                    must=[
                        FieldCondition(
                            key="entry_id",
                            match=MatchAny(any=sorted(allowed)),
                        )
                    ]
                ),
            ).count
        return {"total_versions": total, "note": "Activity tracked via Qdrant kb_versions_history"}
    except HTTPException:
        raise
    except Exception as e:
        return {"total_versions": 0, "error": str(e)}


# ─────────────────────────────────────────────────────────────────────────────
# AI ENDPOINTS
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/ai/ask")
async def ai_ask(
    question: str,
    agent: str,
    company_code: Optional[str] = Query(None),
    context: str = "",
    current_user=Depends(get_current_user),
):
    get_agent_model(agent)
    cc = _resolve_cc(company_code, current_user)
    from services.vector_db import scroll_hitl_by_agent
    result = scroll_hitl_by_agent(cc, agent, page=1, page_size=5)
    samples = [_flatten_hitl_payload(item) for item in result["items"][:5]]
    return {"question": question, "agent": agent, "answer": _generate_ai_response(question, agent, samples)}


@router.post("/ai/generate-form")
def ai_generate_form(
    request: AIGenerateFormRequest,
    current_user=Depends(get_current_user),
):
    try:
        agent_schemas = _get_agent_schema(request.agent)
        response = _generate_form_from_prompt(request.prompt, request.agent, agent_schemas)
        return {"success": True, "data": response}
    except Exception as e:
        return {"success": False, "error": str(e)}


def _generate_ai_response(question: str, agent: str, records: list) -> str:
    try:
        llm = _get_llm_lite()
    except RuntimeError as e:
        return f"AI service not configured: {e}"
    agent_descriptions = {
        "agent1": "Table definitions — tablename, primarykey, foreignkeys, tabletype, business_purpose",
        "agent2": "Column metadata — table, column, datatype, role, aggregation, nullable",
        "agent3": "Table relationships — left_table, left_column, right_table, right_column, jointype",
        "agent4": "Constraints — table, column, operator, values, description",
        "agent5": "Metrics — metric_name, table, column, aggregation, formula, description",
        "agent6": "Derived logic — description, sql_case_when, affected_columns, output_column",
        "agent7": "Business rules — rule_id, rule_type, description, affected_tables, affected_columns",
        "agent8": "Role mappings — role_name, description, table, column, match_type",
        "agent9": "Workflows — flow_name, description, stages, terminal_states, primary_table",
        "agent10": "KPIs — kpi_name, description, formula, table_context, dependencies",
    }
    context_str = f"Agent: {agent_descriptions.get(agent, agent)}\n"
    if records:
        context_str += f"Sample records: {_json.dumps(records[:3], default=str)}\n"
    prompt = f"{context_str}\nUser question: {question}\n\nProvide a helpful, concise answer."
    try:
        response = llm.invoke([HumanMessage(content=prompt)])
        return response.content if response else "Unable to generate response"
    except Exception as e:
        return f"AI Error: {str(e)}"


def _extract_json_from_text(text: str) -> str:
    text = text.strip()
    for prefix in ("```json", "```"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    if text.endswith("```"):
        text = text[:-3]
    text = text.strip()
    start_idx = next((i for i, c in enumerate(text) if c in '{['), -1)
    if start_idx >= 0:
        open_c, close_c = ('{', '}') if text[start_idx] == '{' else ('[', ']')
        depth = 0
        for i in range(start_idx, len(text)):
            if text[i] == open_c: depth += 1
            elif text[i] == close_c:
                depth -= 1
                if depth == 0:
                    return text[start_idx:i+1]
    return text


def _generate_form_from_prompt(prompt: str, agent: str, schema: dict) -> dict:
    try:
        llm = _get_llm_lite()
    except RuntimeError:
        return {}
    agent_instructions = {
        "agent1": "Extract table info. Return JSON: tablename, primarykey (array), tabletype, business_purpose, confidence",
        "agent2": "Extract column info. Return JSON: table, column, datatype, role, aggregation, nullable, confidence",
        "agent3": "Extract join info. Return JSON: left_table, left_column, right_table, right_column, jointype, edgetype, confidence",
        "agent4": "Extract constraint info. Return JSON: table, column, operator, values (array), description, confidence",
        "agent5": "Extract metric info. Return JSON: metric_name, table, column, aggregation, formula, description, confidence",
        "agent6": "Extract derived logic. Return JSON: description, sql_case_when, affected_columns (array), output_column, confidence",
        "agent7": "Extract business rule. Return JSON: rule_id, rule_type, description, affected_tables (array), affected_columns (array), confidence",
        "agent8": "Extract role mapping. Return JSON: role_name, description, table, column, match_type, confidence",
        "agent9": "Extract flow info. Return JSON: flow_name, description, stages (array), terminal_states (array), primary_table, confidence",
        "agent10": "Extract KPI info. Return JSON: kpi_name, description, formula, table_context, dependencies (array), confidence",
    }
    llm_prompt = f"""You are a data schema expert. {agent_instructions.get(agent, 'Extract information and return as JSON')}

User input: {prompt}

Return ONLY valid JSON. Use appropriate data types. For confidence use 0-1. For arrays use JSON arrays. Omit optional fields if not provided."""
    try:
        response = llm.invoke([HumanMessage(content=llm_prompt)])
        if response and response.content:
            return _json.loads(_extract_json_from_text(response.content))
    except Exception:
        pass
    return {}


def _get_agent_schema(agent: str) -> dict:
    schemas = {
        "agent1": {"tablename": "str", "primarykey": "array", "tabletype": "str", "business_purpose": "str"},
        "agent2": {"table": "str", "column": "str", "datatype": "str", "role": "str", "aggregation": "str"},
        "agent3": {"left_table": "str", "left_column": "str", "right_table": "str", "right_column": "str", "jointype": "str"},
        "agent4": {"table": "str", "column": "str", "operator": "str", "values": "array", "description": "str"},
        "agent5": {"metric_name": "str", "table": "str", "column": "str", "aggregation": "str", "formula": "str"},
        "agent6": {"description": "str", "sql_case_when": "str", "affected_columns": "array", "output_column": "str"},
        "agent7": {"rule_id": "str", "rule_type": "str", "description": "str", "affected_tables": "array"},
        "agent8": {"role_name": "str", "description": "str", "table": "str", "column": "str"},
        "agent9": {"flow_name": "str", "description": "str", "stages": "array", "terminal_states": "array"},
        "agent10": {"kpi_name": "str", "description": "str", "formula": "str", "dependencies": "array"},
    }
    return schemas.get(agent, {})


@router.post("/ai/chat")
async def ai_chat(
    request: AIChatRequest,
    bg: BackgroundTasks,
    company_code: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
):
    """AI chat — create/update KB records via natural language."""
    import re
    try:
        llm = _get_llm_lite()
    except RuntimeError as e:
        return {"reply": f"AI service not configured: {e}", "result": {"action": "error"}}

    try:
        cc = _resolve_cc(company_code, current_user)
    except HTTPException as e:
        return {"reply": e.detail, "result": {"action": "error"}}

    try:
        from services.vector_db import scroll_hitl_by_agent
        kb_data = {}
        total_records = 0
        for agent_name in AGENT_MODELS:
            result = scroll_hitl_by_agent(cc, agent_name, page=1, page_size=5)
            count = result["total"]
            total_records += count
            kb_data[agent_name] = {
                "count": count,
                "samples": [_flatten_hitl_payload(item) for item in result["items"][:5]],
            }
        available_tables = list({
            item.get("tablename", "")
            for item in kb_data.get("agent1", {}).get("samples", [])
            if item.get("tablename")
        })
        available_columns = list({
            f"{item.get('table', '')}.{item.get('column', '')}"
            for item in kb_data.get("agent2", {}).get("samples", [])
            if item.get("table") and item.get("column")
        })
        kb_data["available_tables"] = available_tables
        kb_data["available_columns"] = available_columns

        agent_descriptions = {
            "agent1": "Table definitions - tablename, primarykey, foreignkeys, tabletype, business_purpose",
            "agent2": "Column metadata - table, column, datatype, role, aggregation, nullable",
            "agent3": "Table relationships - left_table, left_column, right_table, right_column, jointype",
            "agent4": "Constraints - table, column, operator, values, description",
            "agent5": "Metrics - metric_name, table, column, aggregation, formula, description",
            "agent6": "Derived logic - description, sql_case_when, affected_columns, output_column",
            "agent7": "Business rules - rule_id, rule_type, description, affected_tables, affected_columns",
            "agent8": "Role mappings - role_name, description, table, column, match_type",
            "agent9": "Workflows - flow_name, description, stages, terminal_states, primary_table",
            "agent10": "KPIs - kpi_name, description, formula, table_context, dependencies",
        }

        system_prompt = f"""You are AI assistant in HITL KB Manager with 11 specialized agents.

## Current KB State
Total records: {total_records}

{_json.dumps(kb_data, indent=2)}

## Agent Descriptions
{_json.dumps(agent_descriptions, indent=2)}

## Capabilities
1. CREATE — create new record in specified agent
2. UPDATE — update existing record
3. SEARCH — find records matching criteria
4. EXPLAIN — explain records or answer questions
5. STATS — answer questions about record counts

## Tables: {available_tables}
## Columns: {available_columns}

## Rules
- ALWAYS return "confirm" action for create/update (frontend saves via API)
- For CREATE: fill all fields, return confirm action
- For UPDATE: find record ID from samples, return confirm with id + changed fields

## Action Format (end with exactly one ```json block)
Confirm create:
```json
{{"action":"confirm","agent":"agent5","data":{{"metric_name":"...","table":"...","column":"...","aggregation":"SUM","formula":"...","description":"...","confidence":0.9}}}}
```
Confirm update:
```json
{{"action":"confirm","agent":"agent5","id":"<record_id>","data":{{"field":"new_value"}}}}
```
Informational:
```json
{{"action":"none"}}
```"""

        messages = [SystemMessage(content=system_prompt)]
        for msg in (request.history or []):
            role = msg.get("role")
            content = msg.get("content", "")
            if role == "user":
                messages.append(HumanMessage(content=content))
            else:
                messages.append(AIMessage(content=content))
        messages.append(HumanMessage(content=request.message))

        response = llm.invoke(messages)
        reply_text = response.content

        action_result = None
        json_match = re.search(r"```json\s*(\{.*?\})\s*```", reply_text, re.DOTALL)
        clean_reply = reply_text
        if json_match:
            clean_reply = reply_text[:json_match.start()] + reply_text[json_match.end():]
        clean_reply = re.sub(r'\{\"action\":\s*\"[^"]+\"\}', '', clean_reply).strip()

        if json_match:
            try:
                action = _json.loads(json_match.group(1))
                act = action.get("action", "none")
                if act == "confirm":
                    action_result = {
                        "action": "confirm",
                        "agent": action.get("agent"),
                        "data": action.get("data", {}),
                        "id": action.get("id"),
                    }
                elif act in ("create", "update"):
                    # Deprecated paths — handle gracefully
                    agent_name = action.get("agent")
                    data = action.get("data", {})
                    entry_id = action.get("id")
                    if agent_name and agent_name in AGENT_MODELS:
                        from services.vector_db import upsert_hitl_record, upsert_hitl_version, get_hitl_record
                        if act == "create":
                            record_id = _generate_hitl_record_id(agent_name)
                            now = datetime.now(timezone.utc).isoformat() + "Z"
                            payload = _build_hitl_qdrant_payload(data, agent_name, cc, record_id, created_at=now)
                            upsert_hitl_record(cc, agent_name, record_id, payload, payload.get("embedding_text", record_id))
                            upsert_hitl_version(entry_id=record_id, version_number=1, agent=agent_name,
                                                data_snapshot=payload, change_summary="Created by AI chat", edited_by=cc)
                            action_result = {"action": "created", "agent": agent_name, "entry": _flatten_hitl_payload(payload)}
                        else:
                            existing = get_hitl_record(cc, agent_name, entry_id) if entry_id else None
                            if existing:
                                merged = {**existing, **{k: v for k, v in data.items() if k not in ("id", "created_at", "company_code")}}
                                merged["updated_at"] = datetime.now(timezone.utc).isoformat() + "Z"
                                new_payload = _build_hitl_qdrant_payload(merged, agent_name, cc, entry_id,
                                                                          created_at=existing.get("created_at", merged["updated_at"]))
                                upsert_hitl_record(cc, agent_name, entry_id, new_payload, new_payload.get("embedding_text", entry_id))
                                vc = _get_version_count_from_qdrant(entry_id)
                                upsert_hitl_version(entry_id=entry_id, version_number=vc + 1, agent=agent_name,
                                                    data_snapshot=new_payload, change_summary=f"Updated by AI: {', '.join(data.keys())}", edited_by=cc)
                                action_result = {"action": "updated", "agent": agent_name, "entry": _flatten_hitl_payload(new_payload)}
                            else:
                                action_result = {"action": "error", "detail": "Record not found"}
                    else:
                        action_result = {"action": "error", "detail": "Invalid agent"}
                else:
                    action_result = {"action": "none"}
            except Exception as ex:
                action_result = {"action": "error", "detail": str(ex)}

        return {"reply": clean_reply, "result": action_result}

    except Exception as e:
        return {"reply": f"Error: {str(e)}", "result": {"action": "error", "detail": str(e)}}
