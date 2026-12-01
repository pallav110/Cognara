import uuid
import json as _json
import re
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Query
from sqlalchemy.orm import Session
from sqlalchemy import and_
from typing import Optional
import sys
import os

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_core.messages import HumanMessage, AIMessage, SystemMessage
from services.runtime_settings import get_gemini_api_key

from hitl_database import get_db
from hitl_models import (
    Agent1Table, Agent2Column, Agent3Join, Agent4Constraint, Agent5Metric,
    Agent6DerivedLogic, Agent7BusinessRule, Agent8RoleMapping, Agent9Flow,
    Agent10KPI, KBVersion, KBActivityLog,
)
from hitl_schemas import AIGenerateFormRequest, AIChatRequest
from qdrant_service import QdrantService, get_qdrant_client, BATCH_SIZE

router = APIRouter()

# ── Qdrant lazy init ──────────────────────────────────────────────────────────
_qdrant_service = None


def get_qdrant() -> QdrantService:
    global _qdrant_service
    if _qdrant_service is None:
        _qdrant_service = QdrantService()
    return _qdrant_service


def _run_embed_and_update(record_id: str, model_cls, record_dict: dict, agent_name: str, company_code: str):
    """Background task: run embed job then update embed_status in SQLite."""
    try:
        from embedding_service import enqueue, run_job, get_job_status
        job_id = enqueue(record_dict, "upsert", agent_name, company_code)
        run_job(job_id)
        final_status = get_job_status(job_id)
    except Exception as e:
        print(f"[HITL] Embed failed for {record_id}: {e}")
        final_status = "error"
    try:
        from hitl_database import SessionLocal
        db = SessionLocal()
        try:
            record = db.get(model_cls, record_id)
            if record:
                record.embed_status = "done" if final_status == "done" else "failed"
                db.commit()
        finally:
            db.close()
    except Exception as e:
        print(f"[HITL] embed_status update failed for {record_id}: {e}")


def _embed_in_background(record_dict: dict, agent_name: str, company_code: str, bg: BackgroundTasks, model_cls=None):
    if not company_code:
        return
    record_id = record_dict.get("id", "")
    if model_cls and record_id:
        bg.add_task(_run_embed_and_update, record_id, model_cls, record_dict, agent_name, company_code)
    else:
        try:
            from embedding_service import enqueue, run_job
            job_id = enqueue(record_dict, "upsert", agent_name, company_code)
            bg.add_task(run_job, job_id)
        except Exception as e:
            print(f"[HITL] Embed enqueue failed: {e}")


# ── Gemini lazy init (langchain pattern) ─────────────────────────────────────
_gemini_cache: dict = {}


def _get_gemini_model():
    """Return (api_key, ChatGoogleGenerativeAI) or (None, None)."""
    api_key = get_gemini_api_key()
    if not api_key:
        return None, None
    cached = _gemini_cache.get(api_key)
    if cached is None:
        cached = ChatGoogleGenerativeAI(model="gemini-2.5-flash", api_key=api_key)
        _gemini_cache[api_key] = cached
    return api_key, cached


# ── Agent model map ───────────────────────────────────────────────────────────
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


def get_agent_model(agent: str):
    if agent not in AGENT_MODELS:
        raise HTTPException(404, f"Agent {agent} not found")
    return AGENT_MODELS[agent]


# ── Shared helpers ────────────────────────────────────────────────────────────

def generate_agent_id(db: Session, agent: str, model) -> str:
    agent_num = agent.replace("agent", "")
    existing_records = db.query(model).all()
    max_num = 0
    for record in existing_records:
        if hasattr(record, "id") and record.id.startswith(f"a{agent_num}-"):
            try:
                num = int(record.id.split("-")[1])
                max_num = max(max_num, num)
            except (IndexError, ValueError):
                continue
    return f"a{agent_num}-{max_num + 1}"


def log_activity(db: Session, action: str, agent: str, entry_id: str = None, entry_name: str = None, detail: str = ""):
    db.add(KBActivityLog(
        action=action,
        entry_id=entry_id,
        entry_name=entry_name or f"{agent}:{entry_id}",
        detail=detail,
        edited_by=agent,
        timestamp=datetime.now(timezone.utc),
    ))
    db.commit()


def record_to_dict(record, agent: str) -> dict:
    result = {
        "id": record.id,
        "agent": agent,
        "embedding_text": record.embedding_text,
        "confidence": record.confidence,
        "embed_status": record.embed_status,
        "created_at": record.created_at.isoformat() + "Z" if record.created_at else None,
        "updated_at": record.updated_at.isoformat() + "Z" if record.updated_at else None,
        "deleted_at": record.deleted_at.isoformat() + "Z" if record.deleted_at else None,
    }
    for column in record.__table__.columns:
        col_name = column.name
        if col_name not in result:
            value = getattr(record, col_name, None)
            result[col_name] = value.isoformat() + "Z" if isinstance(value, datetime) else value
    return result


def _create_version(db: Session, entry_id: str, agent: str, data: dict, change_summary: str = ""):
    current_versions = db.query(KBVersion).filter(KBVersion.entry_id == entry_id).count()
    version_number = current_versions + 1
    db.add(KBVersion(
        entry_id=entry_id,
        version_number=version_number,
        data_snapshot=data,
        change_summary=change_summary,
        edited_by=agent,
        timestamp=datetime.now(timezone.utc),
    ))
    db.commit()
    try:
        get_qdrant().upsert_version(
            entry_id=entry_id,
            version_number=version_number,
            agent=agent,
            data_snapshot=data,
            change_summary=change_summary,
            edited_by=agent,
        )
    except Exception as e:
        print(f"[WARNING] Failed to sync version to Qdrant: {e}")


# ── AI helpers ────────────────────────────────────────────────────────────────

_AGENT_DESCRIPTIONS = {
    "agent1": "Table Extraction & Classification - stores table definitions, primary keys, foreign keys, and business descriptions",
    "agent2": "Column Intelligence - profiles columns, identifies roles (identifier, metric, temporal, regular), and aggregation functions",
    "agent3": "Relationship Engine - discovers table relationships and joins (INNER, LEFT, RIGHT, FULL)",
    "agent4": "Constraints - extracts NOT NULL, UNIQUE, CHECK, DEFAULT constraints",
    "agent5": "Metrics - identifies business metrics and aggregation functions (SUM, AVG, COUNT, MIN, MAX)",
    "agent6": "Derived Logic - extracts computed columns and conditional derivations using CASE WHEN",
    "agent7": "Business Rules - extracts business constraints and policies from SOPs",
    "agent8": "Role Mapping - maps user roles and access control",
    "agent9": "Flows - identifies process stages and workflows",
    "agent10": "KPIs - defines key performance indicators",
}

_AGENT_INSTRUCTIONS = {
    "agent1": "Extract table information. Return JSON with: tablename, primarykey (array), tabletype, business_purpose, confidence",
    "agent2": "Extract column information. Return JSON with: table, column, datatype, role, aggregation, nullable, confidence",
    "agent3": "Extract join information. Return JSON with: left_table, left_column, right_table, right_column, jointype, edgetype, confidence",
    "agent4": "Extract constraint information. Return JSON with: table, column, operator, values (array), description, confidence",
    "agent5": "Extract metric information. Return JSON with: metric_name, table, column, aggregation, formula, description, confidence",
    "agent6": "Extract derived logic. Return JSON with: description, sql_case_when, affected_columns (array), output_column, confidence",
    "agent7": "Extract business rule. Return JSON with: rule_id, rule_type, description, affected_tables (array), affected_columns (array), confidence",
    "agent8": "Extract role mapping. Return JSON with: role_name, description, table, column, match_type, confidence",
    "agent9": "Extract flow information. Return JSON with: flow_name, description, stages (array), terminal_states (array), primary_table, confidence",
    "agent10": "Extract KPI information. Return JSON with: kpi_name, description, formula, table_context, dependencies (array), confidence",
}


def get_agent_schema(agent: str) -> dict:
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


def extract_json_from_text(text: str) -> str:
    text = text.strip()
    if text.startswith("```json"):
        text = text[7:]
    if text.startswith("```"):
        text = text[3:]
    if text.endswith("```"):
        text = text[:-3]
    text = text.strip()
    start_idx = -1
    for i, char in enumerate(text):
        if char in "{[":
            start_idx = i
            break
    if start_idx >= 0:
        if text[start_idx] == "{":
            depth = 0
            for i in range(start_idx, len(text)):
                if text[i] == "{":
                    depth += 1
                elif text[i] == "}":
                    depth -= 1
                    if depth == 0:
                        return text[start_idx : i + 1]
        elif text[start_idx] == "[":
            depth = 0
            for i in range(start_idx, len(text)):
                if text[i] == "[":
                    depth += 1
                elif text[i] == "]":
                    depth -= 1
                    if depth == 0:
                        return text[start_idx : i + 1]
    return text


def generate_ai_response(question: str, agent: str, records: list) -> str:
    api_key, llm = _get_gemini_model()
    if not api_key:
        return "AI service not configured. Please set GEMINI_API_KEY."
    try:
        context_str = f"Agent: {_AGENT_DESCRIPTIONS.get(agent, agent)}\n"
        if records:
            context_str += f"Sample records: {_json.dumps([record_to_dict(r, agent) for r in records[:3]], default=str)}\n"
        prompt = f"""{context_str}
User question: {question}

Provide a helpful, concise answer about the data or this agent."""
        response = llm.invoke([HumanMessage(content=prompt)])
        return response.content if response else "Unable to generate response"
    except Exception as e:
        return f"AI Error: {str(e)}"


def generate_form_from_prompt(prompt: str, agent: str, schema: dict) -> dict:
    api_key, llm = _get_gemini_model()
    if not api_key:
        return {}
    try:
        instruction = _AGENT_INSTRUCTIONS.get(agent, "Extract information and return as JSON")
        gemini_prompt = f"""You are a data schema expert. {instruction}

User input: {prompt}

Return ONLY valid JSON with the extracted fields. Use appropriate data types (strings, arrays, numbers, booleans).
For confidence, use a value between 0 and 1.
For arrays, use JSON arrays like ["value1", "value2"].
For optional fields, omit them if not provided."""
        response = llm.invoke([HumanMessage(content=gemini_prompt)])
        if response and response.content:
            try:
                return _json.loads(extract_json_from_text(response.content))
            except Exception:
                return {}
        return {}
    except Exception:
        return {}


# ═════════════════════════════════════════════════════════════════════════════
# CRUD ENDPOINTS
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/{agent}/records")
def list_agent_records(
    agent: str,
    db: Session = Depends(get_db),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    model = get_agent_model(agent)
    query = db.query(model).filter(model.deleted_at == None)
    total = query.count()
    start = (page - 1) * page_size
    records = query.order_by(model.created_at.desc()).offset(start).limit(page_size).all()
    return {"total": total, "page": page, "page_size": page_size, "agent": agent,
            "items": [record_to_dict(r, agent) for r in records]}


@router.get("/{agent}/records/filter")
def filter_records(
    agent: str,
    field: str = Query(None),
    value: str = Query(None),
    operator: str = Query("contains"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    model = get_agent_model(agent)
    query = db.query(model).filter(model.deleted_at == None)
    if field and value:
        if not hasattr(model, field):
            raise HTTPException(400, f"Field {field} not found in {agent}")
        col = getattr(model, field)
        if operator == "contains":
            query = query.filter(col.ilike(f"%{value}%"))
        elif operator == "equals":
            query = query.filter(col == value)
        elif operator == "startswith":
            query = query.filter(col.ilike(f"{value}%"))
        elif operator == "endswith":
            query = query.filter(col.ilike(f"%{value}"))
        elif operator == "gt":
            query = query.filter(col > value)
        elif operator == "lt":
            query = query.filter(col < value)
    total = query.count()
    start = (page - 1) * page_size
    records = query.order_by(model.created_at.desc()).offset(start).limit(page_size).all()
    return {"total": total, "page": page, "page_size": page_size, "agent": agent,
            "filter": {"field": field, "value": value, "operator": operator},
            "items": [record_to_dict(r, agent) for r in records]}


@router.get("/{agent}/records/sort")
def sort_records(
    agent: str,
    sort_by: str = Query("created_at"),
    order: str = Query("desc"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    model = get_agent_model(agent)
    if not hasattr(model, sort_by):
        raise HTTPException(400, f"Field {sort_by} not found in {agent}")
    query = db.query(model).filter(model.deleted_at == None)
    col = getattr(model, sort_by)
    query = query.order_by(col.asc() if order.lower() == "asc" else col.desc())
    total = query.count()
    start = (page - 1) * page_size
    records = query.offset(start).limit(page_size).all()
    return {"total": total, "page": page, "page_size": page_size, "agent": agent,
            "sort": {"by": sort_by, "order": order},
            "items": [record_to_dict(r, agent) for r in records]}


@router.get("/{agent}/records/{id}")
def get_agent_record(agent: str, id: str, db: Session = Depends(get_db)):
    model = get_agent_model(agent)
    record = db.get(model, id)
    if not record:
        raise HTTPException(404, f"Record not found in {agent}")
    return record_to_dict(record, agent)


@router.post("/{agent}/records", status_code=201)
def create_agent_record(
    agent: str,
    body: dict,
    bg: BackgroundTasks,
    db: Session = Depends(get_db),
    company_code: Optional[str] = Query(None),
):
    model = get_agent_model(agent)
    record_id = generate_agent_id(db, agent, model)
    record_data = {
        "id": record_id,
        "embedding_text": body.get("embedding_text", f"Record in {agent}"),
        "confidence": body.get("confidence", 0.75),
        "embed_status": "pending",
    }
    for key, value in body.items():
        if key not in ["embedding_text", "confidence"] and hasattr(model, key):
            record_data[key] = value
    record = model(**record_data)
    db.add(record)
    db.commit()
    db.refresh(record)
    _create_version(db, record_id, agent, record_to_dict(record, agent), "Initial creation")
    log_activity(db, "created", agent, record_id, str(body.get("name", record_id)), f"New record created in {agent}")
    entry_dict = record_to_dict(record, agent)
    _embed_in_background(entry_dict, agent, company_code or "", bg, model_cls=model)
    return entry_dict


@router.put("/{agent}/records/{id}")
def update_agent_record(
    agent: str,
    id: str,
    body: dict,
    bg: BackgroundTasks,
    db: Session = Depends(get_db),
    company_code: Optional[str] = Query(None),
):
    model = get_agent_model(agent)
    record = db.get(model, id)
    if not record:
        raise HTTPException(404, f"Record not found in {agent}")
    if record.deleted_at:
        raise HTTPException(400, "Cannot edit deleted record")
    old_data = record_to_dict(record, agent)
    for key, value in body.items():
        if hasattr(record, key) and key not in ["id", "created_at", "deleted_at"]:
            col = getattr(model, key).type
            if hasattr(col, "python_type") and col.python_type == bool:
                if value == "" or value is None:
                    value = False
                elif isinstance(value, str):
                    value = value.lower() in ("true", "1", "yes")
            elif hasattr(col, "python_type") and col.python_type in (int, float):
                if value == "" or value is None:
                    value = None
                else:
                    try:
                        value = col.python_type(value)
                    except (ValueError, TypeError):
                        value = None
            elif hasattr(col, "python_type") and col.python_type == list:
                if value == "" or value is None:
                    value = []
                elif isinstance(value, str):
                    try:
                        value = _json.loads(value)
                    except Exception:
                        value = []
            setattr(record, key, value)
    record.embed_status = "pending"
    record.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(record)
    new_data = record_to_dict(record, agent)
    existing_versions = db.query(KBVersion).filter(KBVersion.entry_id == id).count()
    if existing_versions == 0:
        db.add(KBVersion(
            entry_id=id, version_number=0, data_snapshot=old_data,
            change_summary="Original state before first edit",
            edited_by="system", timestamp=datetime.now(timezone.utc),
        ))
        try:
            get_qdrant().upsert_version(
                entry_id=id, version_number=0, agent=agent, data_snapshot=old_data,
                change_summary="Original state before first edit", edited_by="system",
            )
        except Exception as e:
            print(f"[Warning] Failed to sync v0 to Qdrant: {e}")
        _create_version(db, id, agent, new_data, f"First edit: Updated {', '.join(body.keys())}")
    else:
        _create_version(db, id, agent, new_data, f"Updated {', '.join(body.keys())}")
    log_activity(db, "updated", agent, id, str(body.get("name", id)), f"Record updated in {agent}")
    entry_dict = record_to_dict(record, agent)
    _embed_in_background(entry_dict, agent, company_code or "", bg, model_cls=model)
    return entry_dict


@router.delete("/{agent}/records/{id}")
def delete_agent_record(
    agent: str,
    id: str,
    db: Session = Depends(get_db),
    company_code: Optional[str] = Query(None),
):
    model = get_agent_model(agent)
    record = db.get(model, id)
    if not record:
        raise HTTPException(404, f"Record not found in {agent}")
    record.deleted_at = datetime.now(timezone.utc)
    db.commit()

    qdrant_deleted = False
    qdrant_detail = "no company_code"
    if company_code:
        try:
            from qdrant_client.models import HasIdCondition
            client, _ = get_qdrant_client()
            collection_name = f"knowledge_base_{company_code}"
            # Deterministic point ID — must match embedding_service.run_job formula
            agent_num = int(agent.replace("agent", ""))
            record_num = int(id.split("-")[1])
            point_id = agent_num * 1_000_000 + record_num
            client.delete(
                collection_name=collection_name,
                points_selector=HasIdCondition(has_id=[point_id]),
            )
            qdrant_deleted = True
            qdrant_detail = f"removed point {point_id} from {collection_name}"
        except Exception as e:
            qdrant_detail = str(e)
            print(f"[HITL] Qdrant delete failed for {id}: {e}")

    log_activity(db, "deleted", agent, id, str(id), f"Record deleted in {agent}")
    return {"deleted": id, "agent": agent, "qdrant_deleted": qdrant_deleted, "qdrant_detail": qdrant_detail}


# ═════════════════════════════════════════════════════════════════════════════
# VERSION HISTORY
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/{agent}/records/{id}/versions")
def get_record_versions(agent: str, id: str, db: Session = Depends(get_db)):
    model = get_agent_model(agent)
    record = db.get(model, id)
    if not record:
        raise HTTPException(404, f"Record not found in {agent}")
    versions = (
        db.query(KBVersion).filter(KBVersion.entry_id == id)
        .order_by(KBVersion.version_number.desc()).all()
    )
    return {
        "entry_id": id, "agent": agent, "total_versions": len(versions),
        "versions": [
            {"version_number": v.version_number, "data": v.data_snapshot,
             "change_summary": v.change_summary, "edited_by": v.edited_by,
             "timestamp": v.timestamp.isoformat() + "Z" if v.timestamp else None}
            for v in versions
        ],
    }


@router.post("/{agent}/records/{id}/revert")
def revert_to_version(
    agent: str, id: str,
    version_number: int = Query(..., description="Version number to revert to"),
    db: Session = Depends(get_db),
):
    try:
        model = get_agent_model(agent)
        record = db.get(model, id)
        if not record:
            raise HTTPException(404, f"Record not found in {agent}")
        version = db.query(KBVersion).filter(
            and_(KBVersion.entry_id == id, KBVersion.version_number == version_number)
        ).first()
        if not version:
            raise HTTPException(404, f"Version {version_number} not found for {id}")
        current_version_number = db.query(KBVersion).filter(KBVersion.entry_id == id).count() + 1
        old_data = version.data_snapshot
        for key, value in old_data.items():
            if hasattr(record, key) and key not in ["id", "created_at"]:
                setattr(record, key, value)
        record.updated_at = datetime.now(timezone.utc)
        record.embed_status = "pending"
        db.commit()
        _create_version(db, id, agent, old_data, f"Reverted to version {version_number}")
        try:
            qdrant = get_qdrant()
            reverted_data = record_to_dict(record, agent)
            qdrant.upsert_record(agent, id, reverted_data)
            record.embed_status = "completed"
            db.commit()
        except Exception as e:
            print(f"[WARNING] Failed to update Qdrant after revert: {e}")
        log_activity(db, "reverted", agent, id, str(id), f"Reverted to version {version_number}")
        return {"success": True, "reverted": id, "agent": agent, "to_version": version_number,
                "new_version_number": current_version_number,
                "message": f"Successfully reverted {id} to version {version_number}"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Revert failed: {str(e)}")


@router.get("/{agent}/records/{id}/compare")
def compare_record_versions(agent: str, id: str, v1: int, v2: int, db: Session = Depends(get_db)):
    version1 = db.query(KBVersion).filter(
        and_(KBVersion.entry_id == id, KBVersion.version_number == v1)
    ).first()
    version2 = db.query(KBVersion).filter(
        and_(KBVersion.entry_id == id, KBVersion.version_number == v2)
    ).first()
    if not version1 or not version2:
        raise HTTPException(404, "One or both versions not found")
    data1, data2 = version1.data_snapshot, version2.data_snapshot
    differences = {
        key: {"version_" + str(v1): data1.get(key), "version_" + str(v2): data2.get(key)}
        for key in set(data1.keys()) | set(data2.keys())
        if data1.get(key) != data2.get(key)
    }
    return {"entry_id": id, "agent": agent, "version_1": v1, "version_2": v2,
            "differences": differences, "change_count": len(differences)}


# ═════════════════════════════════════════════════════════════════════════════
# QDRANT VERSION HISTORY
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/qdrant/versions/search")
def search_qdrant_versions(
    q: str,
    agent: Optional[str] = None,
    limit: int = Query(20, ge=1, le=100),
):
    try:
        results = get_qdrant().search_versions(query=q, agent=agent, limit=limit)
        return {"query": q, "agent": agent, "total": len(results), "results": results}
    except Exception as e:
        raise HTTPException(500, f"Version search failed: {str(e)}")


@router.get("/qdrant/versions/count")
def count_qdrant_versions(entry_id: Optional[str] = None):
    try:
        count = get_qdrant().count_versions(entry_id=entry_id)
        return {"entry_id": entry_id, "total_versions": count}
    except Exception as e:
        raise HTTPException(500, f"Count failed: {str(e)}")


@router.get("/qdrant/versions/{entry_id}")
def get_qdrant_versions(entry_id: str, limit: int = Query(100, ge=1, le=500)):
    try:
        versions = get_qdrant().get_versions(entry_id=entry_id, limit=limit)
        return {"entry_id": entry_id, "total_versions": len(versions), "versions": versions}
    except Exception as e:
        raise HTTPException(500, f"Failed to fetch versions from Qdrant: {str(e)}")


@router.get("/versions/all")
def get_all_versions(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    agent: Optional[str] = None,
    db: Session = Depends(get_db),
):
    try:
        query = db.query(KBVersion)
        if agent:
            if agent not in AGENT_MODELS:
                raise HTTPException(400, f"Invalid agent: {agent}")
            agent_num = agent.replace("agent", "")
            query = query.filter(KBVersion.entry_id.like(f"a{agent_num}-%"))
        total = query.count()
        start = (page - 1) * page_size
        versions = query.order_by(KBVersion.timestamp.desc()).offset(start).limit(page_size).all()
        return {
            "total": total, "page": page, "page_size": page_size, "agent_filter": agent,
            "versions": [
                {"id": v.id, "entry_id": v.entry_id, "version_number": v.version_number,
                 "change_summary": v.change_summary, "edited_by": v.edited_by,
                 "timestamp": v.timestamp.isoformat() + "Z" if v.timestamp else None,
                 "data_snapshot": v.data_snapshot}
                for v in versions
            ],
        }
    except Exception as e:
        raise HTTPException(500, f"Failed to fetch versions: {str(e)}")


@router.get("/versions/{entry_id}/{version_number}")
def get_specific_version(entry_id: str, version_number: int, db: Session = Depends(get_db)):
    try:
        current_version = db.query(KBVersion).filter(
            KBVersion.entry_id == entry_id,
            KBVersion.version_number == version_number,
        ).first()
        if not current_version:
            raise HTTPException(404, f"Version not found: {entry_id} v{version_number}")
        previous_version = None
        differences = {}
        if version_number > 0:
            previous_version = db.query(KBVersion).filter(
                KBVersion.entry_id == entry_id,
                KBVersion.version_number == version_number - 1,
            ).first()
            if previous_version:
                prev_data, curr_data = previous_version.data_snapshot, current_version.data_snapshot
                for key in set(prev_data.keys()) | set(curr_data.keys()):
                    prev_val, curr_val = prev_data.get(key), curr_data.get(key)
                    if prev_val != curr_val:
                        differences[key] = {"before": prev_val, "after": curr_val, "changed": True}
                    else:
                        differences[key] = {"value": curr_val, "changed": False}
        response = {
            "entry_id": current_version.entry_id,
            "version_number": current_version.version_number,
            "timestamp": current_version.timestamp.isoformat(),
            "edited_by": current_version.edited_by,
            "change_summary": current_version.change_summary,
            "data_snapshot": current_version.data_snapshot,
        }
        if previous_version:
            response["previous_version"] = {
                "version_number": previous_version.version_number,
                "timestamp": previous_version.timestamp.isoformat(),
                "edited_by": previous_version.edited_by,
                "data_snapshot": previous_version.data_snapshot,
            }
            response["differences"] = differences
            response["total_changes"] = sum(1 for d in differences.values() if d.get("changed", False))
        else:
            response["previous_version"] = None
            response["differences"] = {}
            response["total_changes"] = 0
            response["is_first_version"] = True
        return response
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Failed to fetch version: {str(e)}")


@router.get("/versions/{entry_id}/compare")
def compare_versions(
    entry_id: str,
    v1: int = Query(...),
    v2: int = Query(...),
    db: Session = Depends(get_db),
):
    try:
        version1 = db.query(KBVersion).filter(
            KBVersion.entry_id == entry_id, KBVersion.version_number == v1
        ).first()
        version2 = db.query(KBVersion).filter(
            KBVersion.entry_id == entry_id, KBVersion.version_number == v2
        ).first()
        if not version1:
            raise HTTPException(404, f"Version not found: {entry_id} v{v1}")
        if not version2:
            raise HTTPException(404, f"Version not found: {entry_id} v{v2}")
        data1, data2 = version1.data_snapshot, version2.data_snapshot
        differences = {}
        for key in set(data1.keys()) | set(data2.keys()):
            val1, val2 = data1.get(key), data2.get(key)
            if val1 != val2:
                differences[key] = {"v1_value": val1, "v2_value": val2, "changed": True}
            else:
                differences[key] = {"value": val1, "changed": False}
        return {
            "entry_id": entry_id,
            "version1": {"version_number": version1.version_number,
                         "timestamp": version1.timestamp.isoformat(),
                         "edited_by": version1.edited_by,
                         "change_summary": version1.change_summary, "data": data1},
            "version2": {"version_number": version2.version_number,
                         "timestamp": version2.timestamp.isoformat(),
                         "edited_by": version2.edited_by,
                         "change_summary": version2.change_summary, "data": data2},
            "differences": differences,
            "total_changes": sum(1 for d in differences.values() if d.get("changed", False)),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Version comparison failed: {str(e)}")


# ═════════════════════════════════════════════════════════════════════════════
# SYNC / LOAD
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/qdrant/collections")
def list_qdrant_collections():
    """List all collection names in Qdrant — use this to find the exact collection name."""
    try:
        client, mode = get_qdrant_client()
        collections = client.get_collections()
        names = sorted([c.name for c in collections.collections])
        return {"mode": mode, "count": len(names), "collections": names}
    except Exception as e:
        return {"error": str(e)}


@router.post("/load-from-qdrant")
def load_from_qdrant_endpoint(
    company_code: str = Query("", description="Company code to load from knowledge_base_{company_code}"),
    db: Session = Depends(get_db),
):
    from hitl_database import Base, engine
    from load_from_remote_qdrant import map_to_agent_record, AGENT_MODEL_MAP, extract_embedding_text

    collection_name = f"knowledge_base_{company_code}" if company_code else "knowledge_base_default"
    print(f"\n═══ Loading from Qdrant → SQLite (collection: {collection_name}) ═══")
    try:
        client, mode = get_qdrant_client()
        print(f"✓ Connected in {mode} mode")
        collections = client.get_collections()
        collection_names = [c.name for c in collections.collections]
        if collection_name not in collection_names:
            return {"loaded": 0, "message": f"Collection '{collection_name}' not found in Qdrant",
                    "error": "COLLECTION_NOT_FOUND"}
        print("[SYNC] Dropping and recreating SQLite tables...")
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        total_inserted = 0
        total_skipped = 0
        id_counter = {}
        next_offset = None
        while True:
            points, next_offset = client.scroll(
                collection_name=collection_name, limit=BATCH_SIZE,
                with_payload=True, with_vectors=False, offset=next_offset,
            )
            if not points:
                break
            agent_groups: dict = {}
            for point in points:
                src = point.payload.get("sourceagent", "agent10")
                agent_groups.setdefault(src, []).append(point.payload)
            for agent_name, payloads in agent_groups.items():
                model = AGENT_MODEL_MAP.get(agent_name)
                if not model:
                    total_skipped += len(payloads)
                    continue
                for payload in payloads:
                    try:
                        record_data = map_to_agent_record(payload, model)
                        original_id = record_data["id"]
                        if original_id in id_counter:
                            id_counter[original_id] += 1
                            record_data["id"] = f"{original_id}_dup{id_counter[original_id]}"
                        else:
                            id_counter[original_id] = 0
                        db.add(model(**record_data))
                        db.flush()
                        total_inserted += 1
                    except Exception as e:
                        print(f"[Error] {payload.get('id')}: {e}")
                        total_skipped += 1
            db.commit()
            if not next_offset:
                break
        print(f"✓ Loaded {total_inserted} records from {collection_name}")
        log_activity(db, "loaded", "system", None, None, f"Loaded {total_inserted} records from {collection_name}")
        return {"loaded": total_inserted, "inserted": total_inserted, "skipped": total_skipped,
                "mode": mode, "collection": collection_name,
                "message": f"Successfully loaded {total_inserted} records from {collection_name} ({mode})"}
    except Exception as e:
        print(f"❌ Error loading from Qdrant: {e}")
        import traceback; traceback.print_exc()
        return {"loaded": 0, "message": f"Failed to load from Qdrant: {str(e)}", "error": "QDRANT_LOAD_ERROR"}


@router.post("/load-from-qdrant-legacy")
def load_from_qdrant_legacy_endpoint(db: Session = Depends(get_db)):
    from hitl_database import Base, engine

    print("\n═══ Loading from Qdrant → SQLite (LEGACY) ═══")
    try:
        qdrant = get_qdrant()
        collections = qdrant.client.get_collections()
        if not collections.collections:
            return {"loaded": 0, "message": "Qdrant is empty", "error": "QDRANT_EMPTY"}
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        total_count = 0
        for agent, model in AGENT_MODELS.items():
            print(f"\n[{agent}] Fetching from Qdrant...")
            records = qdrant.get_all_records(agent, limit=10000)
            if not records:
                continue
            for payload in records:
                try:
                    record_id = payload.get("record_id") or payload.get("id")
                    clean_payload = {k: v for k, v in payload.items()
                                     if k not in ["record_id", "agent", "timestamp"]}
                    record_data = {"id": record_id,
                                   "embedding_text": payload.get("embedding_text", ""),
                                   "confidence": payload.get("confidence", 0.75),
                                   "embed_status": "completed", **clean_payload}
                    db.add(model(**record_data))
                    total_count += 1
                except Exception as e:
                    print(f"  Error loading {record_id}: {e}")
            db.commit()
        print(f"\n✓ Total: {total_count} records loaded from Qdrant → SQLite")
        return {"loaded": total_count, "message": "Legacy load completed"}
    except Exception as e:
        print(f"❌ Error: {e}")
        return {"loaded": 0, "message": str(e), "error": "LOAD_ERROR"}


_AGENT_TYPE_MAP = {
    "agent1": "table", "agent2": "column", "agent3": "join",
    "agent4": "constraint", "agent5": "metric", "agent6": "derived_logic",
    "agent7": "business_rule", "agent8": "role_mapping", "agent9": "flow",
    "agent10": "kpi",
}
_NOISE_KEYS = {"id", "embedding_text", "embed_status", "created_at", "updated_at",
               "deleted_at", "agent", "sourceagent", "type", "status", "company_code"}


@router.post("/sync-to-qdrant")
def sync_to_qdrant(
    force: bool = False,
    company_code: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    from qdrant_client.models import PointStruct, SparseVector

    if not company_code:
        return {"synced": 0, "message": "company_code is required", "error": "MISSING_COMPANY_CODE"}

    collection_name = f"knowledge_base_{company_code}"
    print(f"\n═══ Syncing SQLite → Qdrant ({collection_name}) ═══")
    try:
        client, mode = get_qdrant_client()
        qdrant_svc = get_qdrant()
        synced_count = 0
        skipped_count = 0
        error_count = 0

        for agent_name, model in AGENT_MODELS.items():
            if force:
                records = db.query(model).filter(model.deleted_at == None).all()
            else:
                records = db.query(model).filter(
                    model.deleted_at == None,
                    model.embed_status.in_(["pending", "failed"]),
                ).all()

            for record in records:
                try:
                    entry = record_to_dict(record, agent_name)

                    # ── Build KB-compatible payload ───────────────────────────
                    payload = entry.copy()
                    payload["sourceagent"] = agent_name
                    payload["type"] = _AGENT_TYPE_MAP.get(agent_name, agent_name)
                    payload["status"] = entry.get("status") or "accepted"
                    payload["company_code"] = company_code

                    # tables array normalization
                    if not payload.get("tables"):
                        tables_meta = payload.get("tables_meta") or []
                        if tables_meta:
                            payload["tables"] = tables_meta
                        elif payload.get("left_table") and payload.get("right_table"):
                            payload["tables"] = [payload["left_table"], payload["right_table"]]
                        elif payload.get("table"):
                            payload["tables"] = [payload["table"]]
                        else:
                            payload["tables"] = []

                    # columns array normalization
                    if not payload.get("columns"):
                        columns_meta = payload.get("columns_meta") or []
                        if columns_meta:
                            payload["columns"] = columns_meta
                        elif payload.get("column"):
                            payload["columns"] = [payload["column"]]
                        else:
                            payload["columns"] = []

                    # structureddata — mirror all non-noise flat fields
                    if not payload.get("structureddata"):
                        payload["structureddata"] = {
                            k: v for k, v in entry.items()
                            if k not in _NOISE_KEYS and v is not None
                        }

                    # ── Generate vectors ──────────────────────────────────────
                    embedding_text = entry.get("embedding_text", "")
                    if embedding_text:
                        dense_vector = qdrant_svc._generate_dense_vector(embedding_text)
                        sparse_vector = qdrant_svc._generate_sparse_vector(embedding_text)
                    else:
                        dense_vector = [0.0] * 768
                        sparse_vector = SparseVector(indices=[], values=[])

                    # ── Deterministic point ID ────────────────────────────────
                    agent_num = int(agent_name.replace("agent", ""))
                    record_suffix = record.id.split("-")[1]
                    record_num = int("".join(c for c in record_suffix if c.isdigit()) or "0")
                    deterministic_id = agent_num * 1_000_000 + record_num

                    client.upsert(
                        collection_name=collection_name,
                        points=[PointStruct(
                            id=deterministic_id,
                            vector={"dense": dense_vector, "sparse": sparse_vector},
                            payload=payload,
                        )],
                    )
                    record.embed_status = "completed"
                    synced_count += 1
                    print(f"  ✓ {record.id} → {collection_name} (point {deterministic_id})")
                except Exception as e:
                    print(f"  [Error] {record.id}: {e}")
                    record.embed_status = "failed"
                    error_count += 1

            db.commit()

        log_activity(db, "synced", "system", None, None,
                     f"Synced {synced_count} records to {collection_name}")
        return {
            "synced": synced_count, "skipped": skipped_count, "errors": error_count,
            "collection": collection_name,
            "message": f"Synced {synced_count} records → {collection_name} ({mode})",
        }
    except Exception as e:
        print(f"❌ Sync error: {e}")
        import traceback; traceback.print_exc()
        return {"synced": 0, "message": f"Failed to sync: {str(e)}", "error": "SYNC_ERROR"}


# ═════════════════════════════════════════════════════════════════════════════
# QDRANT MANAGEMENT
# ═════════════════════════════════════════════════════════════════════════════

@router.post("/qdrant/versions/backfill")
def backfill_versions_to_qdrant(
    force: bool = False, limit: Optional[int] = None, db: Session = Depends(get_db)
):
    try:
        qdrant = get_qdrant()
        query = db.query(KBVersion).order_by(KBVersion.timestamp.desc())
        if limit:
            query = query.limit(limit)
        sqlite_versions = query.all()
        synced_count = skipped_count = error_count = 0
        for version in sqlite_versions:
            try:
                if not force:
                    existing = qdrant.get_versions(entry_id=version.entry_id, limit=1000)
                    if any(v.get("version_number") == version.version_number for v in existing):
                        skipped_count += 1
                        continue
                agent_num = version.entry_id.split("-")[0].replace("a", "")
                agent = f"agent{agent_num}"
                success = qdrant.upsert_version(
                    entry_id=version.entry_id, version_number=version.version_number, agent=agent,
                    data_snapshot=version.data_snapshot, change_summary=version.change_summary or "",
                    edited_by=version.edited_by or agent,
                )
                synced_count += 1 if success else 0
                if not success:
                    error_count += 1
            except Exception as e:
                print(f"[Error] {version.entry_id} v{version.version_number}: {e}")
                error_count += 1
        return {"total_sqlite_versions": len(sqlite_versions), "synced": synced_count,
                "skipped": skipped_count, "errors": error_count,
                "message": f"Backfilled {synced_count} versions to Qdrant kb_versions_history"}
    except Exception as e:
        import traceback; traceback.print_exc()
        raise HTTPException(500, f"Backfill failed: {str(e)}")


@router.post("/qdrant/versions/create-initial")
def create_initial_versions(
    agent: Optional[str] = None, limit: Optional[int] = None, db: Session = Depends(get_db)
):
    try:
        qdrant = get_qdrant()
        agents_to_process = {agent: AGENT_MODELS[agent]} if agent else AGENT_MODELS
        if agent and agent not in AGENT_MODELS:
            raise HTTPException(400, f"Invalid agent: {agent}")
        total_processed = total_created = total_skipped = total_errors = 0
        for agent_name, model in agents_to_process.items():
            query = db.query(model).filter(model.deleted_at == None)
            if limit:
                query = query.limit(limit)
            for record in query.all():
                try:
                    if db.query(KBVersion).filter(KBVersion.entry_id == record.id).count() > 0:
                        total_skipped += 1
                        continue
                    record_data = record_to_dict(record, agent_name)
                    db.add(KBVersion(
                        entry_id=record.id, version_number=1, data_snapshot=record_data,
                        change_summary="Initial version created during migration",
                        edited_by=agent_name,
                        timestamp=record.created_at or datetime.now(timezone.utc),
                    ))
                    total_created += 1
                    total_processed += 1
                    if total_created % 100 == 0:
                        db.commit()
                except Exception as e:
                    print(f"  [Error] {record.id}: {e}")
                    total_errors += 1
            db.commit()
        new_versions = db.query(KBVersion).filter(
            KBVersion.change_summary == "Initial version created during migration"
        ).all()
        synced_count = 0
        for version in new_versions:
            try:
                agent_num = version.entry_id.split("-")[0].replace("a", "")
                agent_name = f"agent{agent_num}"
                if qdrant.upsert_version(
                    entry_id=version.entry_id, version_number=version.version_number,
                    agent=agent_name, data_snapshot=version.data_snapshot,
                    change_summary=version.change_summary or "",
                    edited_by=version.edited_by or agent_name,
                ):
                    synced_count += 1
            except Exception as e:
                print(f"  [Error] {version.entry_id}: {e}")
        return {"total_processed": total_processed, "versions_created_sqlite": total_created,
                "versions_synced_qdrant": synced_count, "skipped": total_skipped, "errors": total_errors,
                "message": f"Created {total_created} initial versions in SQLite and synced {synced_count} to Qdrant"}
    except HTTPException:
        raise
    except Exception as e:
        import traceback; traceback.print_exc()
        raise HTTPException(500, f"Failed to create initial versions: {str(e)}")


# ═════════════════════════════════════════════════════════════════════════════
# AI ENDPOINTS
# ═════════════════════════════════════════════════════════════════════════════

@router.post("/ai/ask")
def ai_ask(question: str, agent: str, context: str = "", db: Session = Depends(get_db)):
    try:
        model = get_agent_model(agent)
        sample_records = db.query(model).filter(model.deleted_at == None).limit(5).all()
        return {"question": question, "agent": agent,
                "answer": generate_ai_response(question, agent, sample_records)}
    except Exception as e:
        return {"question": question, "agent": agent, "answer": f"Error: {str(e)}"}


@router.post("/ai/generate-form")
def ai_generate_form(request: AIGenerateFormRequest, db: Session = Depends(get_db)):
    try:
        return {"success": True, "data": generate_form_from_prompt(request.prompt, request.agent, get_agent_schema(request.agent))}
    except Exception as e:
        return {"success": False, "error": str(e)}


@router.post("/ai/chat")
def ai_chat(request: AIChatRequest, bg: BackgroundTasks, db: Session = Depends(get_db)):
    api_key, llm = _get_gemini_model()
    if not api_key:
        return {"reply": "AI service not configured. Set GEMINI_API_KEY.", "result": {"action": "error"}}
    try:
        kb_data: dict = {}
        total_records = 0
        for agent_name, model in AGENT_MODELS.items():
            count = db.query(model).filter(model.deleted_at == None).count()
            total_records += count
            kb_data[agent_name] = {"count": count}
        for agent_name, model in AGENT_MODELS.items():
            samples = db.query(model).filter(model.deleted_at == None).limit(5).all()
            kb_data[agent_name]["samples"] = [record_to_dict(r, agent_name) for r in samples]
        agent1_tables = db.query(AGENT_MODELS["agent1"].tablename).filter(AGENT_MODELS["agent1"].deleted_at == None).all()
        kb_data["available_tables"] = list(set(t[0] for t in agent1_tables if t[0]))
        agent2_columns = db.query(AGENT_MODELS["agent2"].table, AGENT_MODELS["agent2"].column).filter(AGENT_MODELS["agent2"].deleted_at == None).all()
        kb_data["available_columns"] = list(set(f"{t}.{c}" for t, c in agent2_columns if t and c))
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
        # Active record context — injected when user has a record open
        active_record = request.active_record or {}
        active_record_section = ""
        if active_record:
            ar_id    = active_record.get("id", "")
            ar_agent = active_record.get("agent") or active_record.get("source_agent") or request.agent or "unknown"
            active_record_section = f"""
## CURRENTLY VIEWED RECORD (user is looking at this right now)
Agent: {ar_agent}
ID: {ar_id}
Full data:
{_json.dumps(active_record, indent=2, default=str)}

When user says "update this", "change this", "edit this", or refers to the current record without specifying an ID,
use agent={ar_agent!r} and id={ar_id!r} in your confirm action.
"""

        system_prompt = f"""You are AI assistant in HITL KB Manager with 10 specialized agents.

## Current KB State
Total records across all agents: {total_records}

{_json.dumps(kb_data, indent=2)}

## Agent Descriptions
{_json.dumps(agent_descriptions, indent=2)}
{active_record_section}
## Your Capabilities
1. CREATE - create new record in specified agent
2. UPDATE - update existing record
3. SEARCH - find records matching criteria
4. EXPLAIN - explain records or answer questions
5. STATS - answer questions about record counts and statistics

## KB Context
Total: {total_records} records
Tables: {kb_data.get("available_tables", [])}
Columns: {kb_data.get("available_columns", [])}
Samples: 5 per agent (includes IDs for update)

## Rules
- Stats → answer directly
- If user references "this record", "current record", "it", or uses "update"/"edit"/"change" without specifying a record,
  assume they mean the CURRENTLY VIEWED RECORD above.
- CREATE:
  1. Match table from available_tables
  2. Match column from available_columns
  3. Use samples for field patterns
  4. Fill ALL fields, return "confirm" action
- UPDATE:
  1. If active record is set and user refers to it implicitly, use its ID directly — no searching needed
  2. Otherwise search samples for existing record matching user description
  3. Propose changes in "confirm" action with id + data
  4. Only include fields that actually change in data
- ALWAYS return "confirm" action for create/update requests (let frontend handle the save)

## Action Format (return ONE json block at end)
Confirm create (propose data for user review):
```json
{{"action":"confirm","agent":"agent5","data":{{"metric_name":"...","table":"...","column":"...","aggregation":"SUM","formula":"...","description":"...","confidence":0.9}}}}
```

Confirm update (propose changes for user review):
```json
{{"action":"confirm","agent":"agent5","id":"<record_id>","data":{{"field":"new_value"}}}}
```

None (informational response):
```json
{{"action":"none"}}
```

End response with exactly one ```json block."""

        messages = [SystemMessage(content=system_prompt)]
        for msg in (request.history or []):
            role = msg.get("role")
            content = msg.get("content", "")
            messages.append(HumanMessage(content=content) if role == "user" else AIMessage(content=content))
        messages.append(HumanMessage(content=request.message))

        response = llm.invoke(messages)
        reply_text = response.content

        action_result = None
        json_match = re.search(r"```json\s*(\{.*?\})\s*```", reply_text, re.DOTALL)
        clean_reply = reply_text
        if json_match:
            clean_reply = reply_text[:json_match.start()] + reply_text[json_match.end():]
        clean_reply = re.sub(r'\{"action":\s*"[^"]+"\}', "", clean_reply).strip()

        company_code = (request.company_code or "").strip()

        if json_match:
            try:
                action = _json.loads(json_match.group(1))
                act = action.get("action", "none")
                if act == "confirm":
                    action_result = {"action": "confirm", "agent": action.get("agent"),
                                     "data": action.get("data", {}), "id": action.get("id")}
                elif act == "create":
                    agent_name = action.get("agent")
                    data = action.get("data", {})
                    if agent_name and agent_name in AGENT_MODELS:
                        model_class = AGENT_MODELS[agent_name]
                        record_id = generate_agent_id(db, agent_name, model_class)
                        record_data = {"id": record_id,
                                       "embedding_text": data.get("embedding_text", f"Record in {agent_name}"),
                                       "confidence": data.get("confidence", 0.75), "embed_status": "pending"}
                        for key, value in data.items():
                            if hasattr(model_class, key):
                                record_data[key] = value
                        record = model_class(**record_data)
                        db.add(record)
                        db.commit()
                        db.refresh(record)
                        _create_version(db, record_id, agent_name, record_to_dict(record, agent_name), "Created by AI")
                        log_activity(db, "created", agent_name, record_id, str(data.get("name", record_id)), f"AI created record in {agent_name}")
                        entry_dict = record_to_dict(record, agent_name)
                        _embed_in_background(entry_dict, agent_name, company_code, bg)
                        action_result = {"action": "created", "agent": agent_name, "entry": entry_dict}
                    else:
                        action_result = {"action": "error", "detail": "Invalid agent"}
                elif act == "update":
                    agent_name = action.get("agent")
                    entry_id = action.get("id")
                    data = action.get("data", {})
                    if agent_name and agent_name in AGENT_MODELS:
                        model_class = AGENT_MODELS[agent_name]
                        record = db.get(model_class, entry_id)
                        if record and not record.deleted_at:
                            old_data = record_to_dict(record, agent_name)
                            for key, value in data.items():
                                if hasattr(record, key) and key not in ["id", "created_at", "deleted_at"]:
                                    setattr(record, key, value)
                            record.embed_status = "pending"
                            record.updated_at = datetime.now(timezone.utc)
                            db.commit()
                            db.refresh(record)
                            _create_version(db, entry_id, agent_name, old_data, f"Updated by AI: {', '.join(data.keys())}")
                            log_activity(db, "updated", agent_name, entry_id, str(entry_id), f"AI updated record in {agent_name}")
                            entry_dict = record_to_dict(record, agent_name)
                            _embed_in_background(entry_dict, agent_name, company_code, bg)
                            action_result = {"action": "updated", "agent": agent_name, "entry": entry_dict}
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
