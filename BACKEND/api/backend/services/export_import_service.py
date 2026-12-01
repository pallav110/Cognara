"""
Knowledge Export / Import Service
----------------------------------
Packages all "learned" data for a company into a portable ZIP so it can be
moved between environments (dev → prod, one DB → another).

What is exported:
  MySQL  : feedback, training examples, company config & docs, personas,
           work categories / departments / category-docs / user preferences,
           connection table preferences, KB pipeline artifacts.
  Qdrant : connection-scoped knowledge_base, feedback_instruction, and
           feedback_sql_example collections for the selected connections.

On import the caller must supply a connection_id_map so that IDs from the
source environment are translated to IDs in the target environment.
"""

from __future__ import annotations

import io
import json
import zipfile
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models import (
    AdminQueryTrainingExample,
    CompanyConfig,
    CompanyConfigDocument,
    Connection,
    ConnectionTablePreference,
    Feedback,
    KBPipelineArtifact,
    PersonaVersion,
    User,
    UserPersonaPreference,
    WorkCategory,
    WorkCategoryDocument,
    WorkDepartment,
)

EXPORT_FORMAT_VERSION = "1.3"


# ─────────────────────────────────────────────────────────────────────────────
# Shared helpers
# ─────────────────────────────────────────────────────────────────────────────

def _row_to_dict(row: Any) -> Dict:
    """ORM row → plain dict; datetime values become ISO strings."""
    d = {c.name: getattr(row, c.name) for c in row.__table__.columns}
    for k, v in d.items():
        if isinstance(v, datetime):
            d[k] = v.isoformat()
    return d


def _parse_dt(value: Any) -> Any:
    """
    Parse an ISO datetime string back to a datetime object.
    Handles both '+00:00' and 'Z' suffixes and naive strings.
    Returns the original value unchanged if it is not a datetime string.
    """
    if not isinstance(value, str):
        return value
    if len(value) < 10 or "T" not in value:
        return value
    normalized = value.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(normalized)
        # Store as naive UTC so MySQL doesn't choke on timezone info
        if dt.tzinfo is not None:
            dt = dt.replace(tzinfo=None)
        return dt
    except ValueError:
        return value


def _parse_datetimes(row: Dict) -> Dict:
    return {k: _parse_dt(v) for k, v in row.items()}


def _remap_connection_id(value: Optional[int], conn_map: Dict[int, int]) -> Optional[int]:
    if value is None:
        return None
    return conn_map.get(int(value), int(value))


# ─────────────────────────────────────────────────────────────────────────────
# MySQL export
# ─────────────────────────────────────────────────────────────────────────────

async def _export_mysql(
    db: AsyncSession,
    company_code: str,
    connection_ids: List[int],
) -> Dict[str, List[Dict]]:
    data: Dict[str, List[Dict]] = {}

    async def fetch(model, *filters):
        r = await db.execute(select(model).where(*filters))
        return [_row_to_dict(row) for row in r.scalars().all()]

    data["company_config"] = await fetch(
        CompanyConfig, CompanyConfig.company_code == company_code
    )
    data["company_config_documents"] = await fetch(
        CompanyConfigDocument, CompanyConfigDocument.company_code == company_code
    )
    data["work_categories"] = await fetch(
        WorkCategory, WorkCategory.company_code == company_code
    )
    data["work_departments"] = await fetch(
        WorkDepartment, WorkDepartment.company_code == company_code
    )
    data["work_category_documents"] = await fetch(
        WorkCategoryDocument, WorkCategoryDocument.company_code == company_code
    )
    data["persona_versions"] = await fetch(
        PersonaVersion, PersonaVersion.company_code == company_code
    )
    data["user_persona_preferences"] = await fetch(
        UserPersonaPreference, UserPersonaPreference.company_code == company_code
    )

    def conn_filter(model, conn_field):
        base = getattr(model, "company_id", None) or getattr(model, "company_code", None)
        company_attr = (
            model.company_id
            if hasattr(model, "company_id")
            else model.company_code
        )
        stmt = select(model).where(company_attr == company_code)
        if connection_ids:
            stmt = stmt.where(conn_field.in_(connection_ids))
        return stmt

    r = await db.execute(conn_filter(Feedback, Feedback.connection_id))
    data["feedback"] = [_row_to_dict(row) for row in r.scalars().all()]

    r = await db.execute(
        conn_filter(AdminQueryTrainingExample, AdminQueryTrainingExample.connection_id)
    )
    data["training_examples"] = [_row_to_dict(row) for row in r.scalars().all()]

    r = await db.execute(
        conn_filter(ConnectionTablePreference, ConnectionTablePreference.connection_id)
    )
    data["connection_table_preferences"] = [_row_to_dict(row) for row in r.scalars().all()]

    r = await db.execute(
        conn_filter(KBPipelineArtifact, KBPipelineArtifact.connection_id)
    )
    data["kb_pipeline_artifacts"] = [_row_to_dict(row) for row in r.scalars().all()]

    return data




# ─────────────────────────────────────────────────────────────────────────────
# Qdrant export
# ─────────────────────────────────────────────────────────────────────────────

def _scroll_collection(client, collection_name: str, scroll_filter=None) -> List[Dict]:
    """Paginated scroll of an entire Qdrant collection → serialisable list."""
    points = []
    offset = None

    while True:
        results, next_offset = client.scroll(
            collection_name=collection_name,
            scroll_filter=scroll_filter,
            limit=100,
            offset=offset,
            with_vectors=True,
            with_payload=True,
        )
        for p in results:
            point_dict: Dict[str, Any] = {"id": p.id, "payload": p.payload or {}}
            if p.vector is not None:
                if isinstance(p.vector, dict):
                    serialized: Dict[str, Any] = {}
                    for name, vec in p.vector.items():
                        if hasattr(vec, "indices"):
                            serialized[name] = {
                                "indices": list(vec.indices),
                                "values": list(vec.values),
                            }
                        else:
                            serialized[name] = list(vec)
                    point_dict["vector"] = serialized
                else:
                    point_dict["vector"] = list(p.vector)
            points.append(point_dict)

        if next_offset is None:
            break
        offset = next_offset

    return points


def _payload_connection_matches(payload: Dict[str, Any], connection_ids: List[int]) -> bool:
    if not connection_ids:
        return True
    value = payload.get("connection_id")
    if value is None:
        return False
    try:
        return int(value) in {int(cid) for cid in connection_ids}
    except (TypeError, ValueError):
        return False


def _export_qdrant(company_code: str, connection_ids: List[int]) -> Dict[str, List[Dict]]:
    from services.vector_db import (
        get_qdrant_client,
        _feedback_instruction_col,
        _feedback_sql_example_col,
    )
    from knowledge_base.storage.qdrant_kb_store import (
        _sanitize_collection_segment,
        get_kb_collection_name,
    )

    client = get_qdrant_client()
    existing = {c.name for c in client.get_collections().collections}
    data: Dict[str, List[Dict]] = {}

    selected_connection_ids = {int(connection_id) for connection_id in connection_ids}
    if not selected_connection_ids:
        prefix = f"knowledge_base_{_sanitize_collection_segment(company_code)}_"
        for collection_name in existing:
            if not collection_name.startswith(prefix):
                continue
            suffix = collection_name.removeprefix(prefix)
            try:
                selected_connection_ids.add(int(suffix))
            except ValueError:
                continue

    collection_resolvers = {
        "knowledge_base": get_kb_collection_name,
        "feedback_instruction": _feedback_instruction_col,
        "feedback_sql_example": _feedback_sql_example_col,
    }
    for data_key, resolver in collection_resolvers.items():
        exported_points: List[Dict] = []
        for connection_id in sorted(selected_connection_ids):
            collection_name = resolver(company_code, connection_id)
            if collection_name not in existing:
                continue
            points = _scroll_collection(client, collection_name)
            exported_points.extend(
                point
                for point in points
                if _payload_connection_matches(
                    point.get("payload", {}),
                    [connection_id],
                )
            )
        if exported_points:
            data[data_key] = exported_points

    return data


# ─────────────────────────────────────────────────────────────────────────────
# Main export entry point
# ─────────────────────────────────────────────────────────────────────────────

async def export_knowledge(
    db: AsyncSession,
    company_code: str,
    connection_ids: Optional[List[int]] = None,
) -> bytes:
    conn_ids = connection_ids or []
    mysql_data = await _export_mysql(db, company_code, conn_ids)

    # Compute the actual connection IDs present in the exported data so the
    # manifest is useful even when the caller passed [] (export all). Resolve
    # each ID to its name so the human reading the ZIP knows what they map to.
    actual_conn_ids: set = set()
    for rows in mysql_data.values():
        for row in rows:
            cid = row.get("connection_id")
            if cid is not None:
                actual_conn_ids.add(int(cid))

    qdrant_data = _export_qdrant(
        company_code,
        conn_ids or sorted(actual_conn_ids),
    )

    connection_summaries: List[Dict] = []
    if actual_conn_ids:
        r = await db.execute(
            select(Connection.id, Connection.connection_name).where(
                Connection.id.in_(actual_conn_ids)
            )
        )
        name_by_id = {row.id: row.connection_name for row in r.all()}
        connection_summaries = [
            {"id": cid, "name": name_by_id.get(cid)}
            for cid in sorted(actual_conn_ids)
        ]

    manifest = {
        "format_version": EXPORT_FORMAT_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "company_code": company_code,
        "connection_ids": sorted(actual_conn_ids),
        "connections": connection_summaries,
        "record_counts": {
            "mysql": {k: len(v) for k, v in mysql_data.items()},
            "qdrant": {k: len(v) for k, v in qdrant_data.items()},
        },
    }

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, indent=2))
        for key, rows in mysql_data.items():
            zf.writestr(f"mysql/{key}.json", json.dumps(rows, indent=2))
        for key, points in qdrant_data.items():
            zf.writestr(f"qdrant/{key}.json", json.dumps(points, indent=2))

    return buf.getvalue()


# ─────────────────────────────────────────────────────────────────────────────
# Preview (reads manifest without importing)
# ─────────────────────────────────────────────────────────────────────────────

def preview_knowledge(zip_bytes: bytes) -> Dict:
    """
    Return the manifest from a knowledge ZIP without importing anything.
    Also extracts the distinct connection_ids present in the MySQL data so the
    caller knows exactly what to put in connection_id_map.
    """
    buf = io.BytesIO(zip_bytes)
    with zipfile.ZipFile(buf, "r") as zf:
        manifest = json.loads(zf.read("manifest.json"))

        # Collect all connection_ids referenced across MySQL rows
        all_conn_ids: set = set()
        for name in zf.namelist():
            if name.startswith("mysql/") and name.endswith(".json"):
                rows = json.loads(zf.read(name))
                for row in rows:
                    cid = row.get("connection_id")
                    if cid is not None:
                        all_conn_ids.add(int(cid))

    manifest["connection_ids_in_data"] = sorted(all_conn_ids)
    return manifest


# ─────────────────────────────────────────────────────────────────────────────
# MySQL import
# ─────────────────────────────────────────────────────────────────────────────

def _company_remap(row: Dict, field: str, src: str, tgt: str) -> Dict:
    if row.get(field) == src:
        row[field] = tgt
    return row


async def _upsert_company_config(
    db: AsyncSession,
    rows: List[Dict],
    src_company: str,
    tgt_company: str,
) -> int:
    count = 0
    for raw in rows:
        row = _parse_datetimes(dict(raw))
        row.pop("id", None)
        _company_remap(row, "company_code", src_company, tgt_company)
        existing = (
            await db.execute(
                select(CompanyConfig).where(CompanyConfig.company_code == row["company_code"])
            )
        ).scalar_one_or_none()
        if existing:
            for k, v in row.items():
                setattr(existing, k, v)
        else:
            db.add(CompanyConfig(**row))
        count += 1
    await db.flush()
    return count


async def _upsert_work_categories(
    db: AsyncSession,
    rows: List[Dict],
    src_company: str,
    tgt_company: str,
) -> Tuple[int, Dict[int, int]]:
    """Returns (count, old_id → new_id map)."""
    id_map: Dict[int, int] = {}
    count = 0
    for raw in rows:
        old_id = raw["id"]
        row = _parse_datetimes(dict(raw))
        row.pop("id", None)
        _company_remap(row, "company_code", src_company, tgt_company)
        existing = (
            await db.execute(
                select(WorkCategory).where(
                    WorkCategory.company_code == row["company_code"],
                    WorkCategory.code == row["code"],
                )
            )
        ).scalar_one_or_none()
        if existing:
            for k, v in row.items():
                setattr(existing, k, v)
            await db.flush()
            id_map[old_id] = existing.id
        else:
            obj = WorkCategory(**row)
            db.add(obj)
            await db.flush()
            id_map[old_id] = obj.id
        count += 1
    return count, id_map


async def _upsert_work_departments(
    db: AsyncSession,
    rows: List[Dict],
    src_company: str,
    tgt_company: str,
    cat_id_map: Dict[int, int],
) -> Tuple[int, Dict[int, int]]:
    """Returns (count, old_id → new_id map)."""
    id_map: Dict[int, int] = {}
    count = 0
    for raw in rows:
        old_id = raw["id"]
        row = _parse_datetimes(dict(raw))
        row.pop("id", None)
        row.pop("created_by_user_id", None)  # user IDs differ between envs
        _company_remap(row, "company_code", src_company, tgt_company)
        if row.get("category_id") is not None:
            row["category_id"] = cat_id_map.get(row["category_id"], row["category_id"])
        existing = (
            await db.execute(
                select(WorkDepartment).where(
                    WorkDepartment.company_code == row["company_code"],
                    WorkDepartment.code == row["code"],
                )
            )
        ).scalar_one_or_none()
        if existing:
            for k, v in row.items():
                setattr(existing, k, v)
            await db.flush()
            id_map[old_id] = existing.id
        else:
            obj = WorkDepartment(**row)
            db.add(obj)
            await db.flush()
            id_map[old_id] = obj.id
        count += 1
    return count, id_map


async def _import_mysql(
    db: AsyncSession,
    mysql_data: Dict[str, List[Dict]],
    conn_map: Dict[int, int],
    target_company_code: str,
    source_company_code: str,
    target_user_id: Optional[int] = None,
) -> Dict[str, Any]:
    counts: Dict[str, Any] = {}
    errors: Dict[str, List[str]] = {}
    training_example_id_map: Dict[int, int] = {}
    feedback_id_map: Dict[int, int] = {}

    # ── 1. company_config — merge on company_code ──────────────────────────
    counts["company_config"] = await _upsert_company_config(
        db, mysql_data.get("company_config", []), source_company_code, target_company_code
    )

    # ── 2. company_config_documents — simple insert (no cross-table FK) ────
    inserted = 0
    errs = []
    for raw in mysql_data.get("company_config_documents", []):
        try:
            row = _parse_datetimes(dict(raw))
            row.pop("id", None)
            _company_remap(row, "company_code", source_company_code, target_company_code)
            async with db.begin_nested():
                db.add(CompanyConfigDocument(**row))
            inserted += 1
        except Exception as e:
            errs.append(str(e))
    counts["company_config_documents"] = inserted
    if errs:
        errors["company_config_documents"] = errs

    # ── 3. work_categories — merge on (company_code, code); build FK map ───
    cat_count, cat_id_map = await _upsert_work_categories(
        db, mysql_data.get("work_categories", []), source_company_code, target_company_code
    )
    counts["work_categories"] = cat_count

    # ── 4. work_departments — remap category_id; build FK map ──────────────
    dept_count, dept_id_map = await _upsert_work_departments(
        db,
        mysql_data.get("work_departments", []),
        source_company_code,
        target_company_code,
        cat_id_map,
    )
    counts["work_departments"] = dept_count

    # ── 5. work_category_documents — remap category_id ─────────────────────
    inserted = 0
    errs = []
    for raw in mysql_data.get("work_category_documents", []):
        try:
            row = _parse_datetimes(dict(raw))
            row.pop("id", None)
            _company_remap(row, "company_code", source_company_code, target_company_code)
            if row.get("category_id") is not None:
                row["category_id"] = cat_id_map.get(row["category_id"], row["category_id"])
            async with db.begin_nested():
                db.add(WorkCategoryDocument(**row))
            inserted += 1
        except Exception as e:
            errs.append(str(e))
    counts["work_category_documents"] = inserted
    if errs:
        errors["work_category_documents"] = errs

    # ── 6. persona_versions — remap category_id + department_id ────────────
    inserted = 0
    errs = []
    for raw in mysql_data.get("persona_versions", []):
        try:
            row = _parse_datetimes(dict(raw))
            row.pop("id", None)
            _company_remap(row, "company_code", source_company_code, target_company_code)
            if row.get("category_id") is not None:
                row["category_id"] = cat_id_map.get(row["category_id"], row["category_id"])
            if row.get("department_id") is not None:
                row["department_id"] = dept_id_map.get(row["department_id"], row["department_id"])
            async with db.begin_nested():
                db.add(PersonaVersion(**row))
            inserted += 1
        except Exception as e:
            errs.append(str(e))
    counts["persona_versions"] = inserted
    if errs:
        errors["persona_versions"] = errs

    # ── 7. user_persona_preferences — skipped on import ────────────────────
    # user_id is NOT NULL + UNIQUE; user IDs differ between environments.
    # Users will configure their own preferences in the target environment.
    counts["user_persona_preferences"] = 0

    # ── 8. feedback — merge on qdrant_point_id (unique); per-row savepoint ──
    inserted = 0
    errs = []
    for raw in mysql_data.get("feedback", []):
        try:
            old_id = raw.get("id")
            row = _parse_datetimes(dict(raw))
            row.pop("id", None)
            _company_remap(row, "company_id", source_company_code, target_company_code)
            row["connection_id"] = _remap_connection_id(row.get("connection_id"), conn_map)
            original_user_id = row.get("user_id")
            user_exists = False
            if original_user_id is not None:
                user_exists = bool(
                    (
                        await db.execute(
                            select(User.id).where(
                                User.id == original_user_id,
                                User.company_id == target_company_code,
                            )
                        )
                    ).scalar_one_or_none()
                )
            row["user_id"] = original_user_id if user_exists else target_user_id
            row["is_migrated"] = 1
            row.pop("session_id", None)
            row.pop("message_id", None)
            row.pop("reviewed_by_user_id", None)
            existing = (
                await db.execute(
                    select(Feedback).where(
                        Feedback.qdrant_point_id == row["qdrant_point_id"]
                    )
                )
            ).scalar_one_or_none()
            async with db.begin_nested():
                if existing:
                    for k, v in row.items():
                        setattr(existing, k, v)
                    obj = existing
                else:
                    obj = Feedback(**row)
                    db.add(obj)
                    await db.flush()
            if old_id is not None:
                feedback_id_map[int(old_id)] = int(obj.id)
            inserted += 1
        except Exception as e:
            errs.append(str(e))
    counts["feedback"] = inserted
    if errs:
        errors["feedback"] = errs

    # ── 9. training_examples — per-row savepoint ────────────────────────────
    inserted = 0
    errs = []
    for raw in mysql_data.get("training_examples", []):
        try:
            old_id = raw.get("id")
            row = _parse_datetimes(dict(raw))
            row.pop("id", None)
            row.pop("created_by_user_id", None)
            row.pop("approved_by_user_id", None)
            _company_remap(row, "company_id", source_company_code, target_company_code)
            row["connection_id"] = _remap_connection_id(row.get("connection_id"), conn_map)
            async with db.begin_nested():
                obj = AdminQueryTrainingExample(**row)
                db.add(obj)
                await db.flush()
                if old_id is not None:
                    training_example_id_map[int(old_id)] = int(obj.id)
            inserted += 1
        except Exception as e:
            errs.append(str(e))
    counts["training_examples"] = inserted
    if errs:
        errors["training_examples"] = errs

    # ── 10. connection_table_preferences — skipped on import ────────────────
    # user_id is NOT NULL; user IDs differ between environments.
    # These table recommendations are auto-regenerated when users connect
    # their databases in the target environment.
    counts["connection_table_preferences"] = 0

    # ── 11. kb_pipeline_artifacts — merge on (company_code, connection_id) ──
    inserted = 0
    errs = []
    for raw in mysql_data.get("kb_pipeline_artifacts", []):
        try:
            row = _parse_datetimes(dict(raw))
            row.pop("id", None)
            _company_remap(row, "company_code", source_company_code, target_company_code)
            row["connection_id"] = _remap_connection_id(row.get("connection_id"), conn_map) or 0
            existing = (
                await db.execute(
                    select(KBPipelineArtifact).where(
                        KBPipelineArtifact.company_code == row["company_code"],
                        KBPipelineArtifact.connection_id == row["connection_id"],
                    )
                )
            ).scalar_one_or_none()
            async with db.begin_nested():
                if existing:
                    for k, v in row.items():
                        setattr(existing, k, v)
                else:
                    db.add(KBPipelineArtifact(**row))
            inserted += 1
        except Exception as e:
            errs.append(str(e))
    counts["kb_pipeline_artifacts"] = inserted
    if errs:
        errors["kb_pipeline_artifacts"] = errs

    await db.commit()
    return {
        "inserted": counts,
        "errors": errors,
        "training_example_id_map": training_example_id_map,
        "feedback_id_map": feedback_id_map,
    }




# ─────────────────────────────────────────────────────────────────────────────
# Qdrant import
# ─────────────────────────────────────────────────────────────────────────────

def _import_qdrant(
    qdrant_data: Dict[str, List[Dict]],
    conn_map: Dict[int, int],
    source_company_code: str,
    target_company_code: str,
    training_example_id_map: Optional[Dict[int, int]] = None,
    feedback_id_map: Optional[Dict[int, int]] = None,
    feedback_point_lookup: Optional[Dict[int, str]] = None,
) -> Dict[str, int]:
    import uuid

    from services.vector_db import (
        get_qdrant_client,
        _feedback_instruction_col,
        _feedback_sql_example_col,
        _init_feedback_instruction_collection_sync,
        _init_feedback_sql_example_collection_sync,
    )
    from qdrant_client.models import (
        PointStruct, SparseVector, VectorParams, SparseVectorParams, Distance,
    )

    DENSE_DIM = 768
    BATCH = 50

    client = get_qdrant_client()
    existing_collections = {c.name for c in client.get_collections().collections}

    def _ensure_collection(name: str):
        if name not in existing_collections:
            client.create_collection(
                collection_name=name,
                vectors_config={"dense": VectorParams(size=DENSE_DIM, distance=Distance.COSINE)},
                sparse_vectors_config={"sparse": SparseVectorParams()},
            )
            existing_collections.add(name)

    def _build_vectors(raw_vec):
        if raw_vec is None:
            return None
        if isinstance(raw_vec, dict):
            built = {}
            for name, v in raw_vec.items():
                if isinstance(v, dict) and "indices" in v:
                    built[name] = SparseVector(indices=v["indices"], values=v["values"])
                else:
                    built[name] = v
            return built
        return raw_vec

    def _payload_belongs_to_source(payload: Dict) -> bool:
        company_values = [
            payload.get("company_id"),
            payload.get("company_code"),
        ]
        company_values = [value for value in company_values if value is not None]
        return not company_values or source_company_code in company_values

    def _payload_has_mapped_connection(payload: Dict) -> bool:
        value = payload.get("connection_id")
        if value is None:
            return False
        if not conn_map:
            return True
        try:
            return int(value) in conn_map
        except (TypeError, ValueError):
            return False

    def _remap_payload(payload: Dict) -> Optional[Dict]:
        if not _payload_belongs_to_source(payload):
            return None
        if not _payload_has_mapped_connection(payload):
            return None

        p = dict(payload)
        if p.get("company_id") == source_company_code:
            p["company_id"] = target_company_code
        if p.get("company_code") == source_company_code:
            p["company_code"] = target_company_code
        if p.get("connection_id") is not None:
            p["connection_id"] = _remap_connection_id(p["connection_id"], conn_map)
        if p.get("doc_type") == "training_example" and p.get("example_id") is not None:
            try:
                old_example_id = int(p["example_id"])
                if training_example_id_map and old_example_id in training_example_id_map:
                    p["example_id"] = training_example_id_map[old_example_id]
            except (TypeError, ValueError):
                pass
        if feedback_id_map:
            old_fid = p.get("feedback_id")
            if old_fid is not None and int(old_fid) in feedback_id_map:
                p["feedback_id"] = feedback_id_map[int(old_fid)]
            sd = p.get("structureddata")
            if isinstance(sd, dict) and sd.get("feedback_id") is not None and int(sd["feedback_id"]) in feedback_id_map:
                sd["feedback_id"] = feedback_id_map[int(sd["feedback_id"])]
        return p

    def _target_point_id(raw_point: Dict, raw_payload: Dict, payload: Dict, data_key: str):
        if data_key in ("feedback_instruction", "feedback_sql_example"):
            # Use the pre-remap feedback_id: feedback_point_lookup is keyed by the
            # *old* Feedback.id, but `payload` has already been rewritten to the
            # new (target) Feedback.id by _remap_payload above.
            rule_id = (
                feedback_point_lookup.get(int(raw_payload["feedback_id"]))
                if feedback_point_lookup and raw_payload.get("feedback_id") is not None
                else None
            )
            if rule_id:
                suffix = ":sql" if data_key == "feedback_sql_example" else ""
                return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{target_company_code}:{rule_id}{suffix}"))
            return raw_point["id"]
        if payload.get("doc_type") == "training_example" and payload.get("example_id") is not None:
            try:
                return 1000000 + int(payload["example_id"])
            except (TypeError, ValueError):
                return raw_point["id"]
        return raw_point["id"]

    from knowledge_base.storage.qdrant_kb_store import get_kb_collection_name

    collection_resolvers = {
        "knowledge_base": get_kb_collection_name,
        "feedback_instruction": _feedback_instruction_col,
        "feedback_sql_example": _feedback_sql_example_col,
    }

    counts: Dict[str, int] = {}
    for data_key, resolver in collection_resolvers.items():
        points_raw = qdrant_data.get(data_key, [])
        if not points_raw:
            counts[data_key] = 0
            continue

        batches: Dict[str, List[PointStruct]] = {}
        imported = 0
        skipped = 0
        for p in points_raw:
            raw_payload = p.get("payload", {})
            payload = _remap_payload(raw_payload)
            if payload is None:
                skipped += 1
                continue
            try:
                target_connection_id = int(payload["connection_id"])
            except (KeyError, TypeError, ValueError):
                skipped += 1
                continue
            target_col = resolver(target_company_code, target_connection_id)
            batch = batches.setdefault(target_col, [])
            batch.append(PointStruct(
                id=_target_point_id(p, raw_payload, payload, data_key),
                vector=_build_vectors(p.get("vector")),
                payload=payload,
            ))
            imported += 1
            if len(batch) >= BATCH:
                if data_key == "feedback_instruction":
                    _init_feedback_instruction_collection_sync(target_company_code, target_connection_id)
                elif data_key == "feedback_sql_example":
                    _init_feedback_sql_example_collection_sync(target_company_code, target_connection_id)
                else:
                    _ensure_collection(target_col)
                client.upsert(collection_name=target_col, points=batch)
                batches[target_col] = []
        for target_col, batch in batches.items():
            if not batch:
                continue
            target_connection_id = int(batch[0].payload["connection_id"])
            if data_key == "feedback_instruction":
                _init_feedback_instruction_collection_sync(target_company_code, target_connection_id)
            elif data_key == "feedback_sql_example":
                _init_feedback_sql_example_collection_sync(target_company_code, target_connection_id)
            else:
                _ensure_collection(target_col)
            client.upsert(collection_name=target_col, points=batch)

        counts[data_key] = imported
        if skipped:
            counts[f"{data_key}_skipped"] = skipped

    return counts


# ─────────────────────────────────────────────────────────────────────────────
# Main import entry point
# ─────────────────────────────────────────────────────────────────────────────

async def import_knowledge(
    db: AsyncSession,
    zip_bytes: bytes,
    connection_id_map: Dict[int, int],
    target_company_code: str,
    target_user_id: Optional[int] = None,
) -> Dict:
    if not target_company_code:
        raise ValueError(
            "target_company_code is required — refusing to silently default to the "
            "source company, which would overwrite its data in place."
        )

    buf = io.BytesIO(zip_bytes)
    with zipfile.ZipFile(buf, "r") as zf:
        names = set(zf.namelist())
        manifest = json.loads(zf.read("manifest.json"))
        source_company = manifest["company_code"]
        target_company = target_company_code

        mysql_data: Dict[str, List[Dict]] = {}
        for name in names:
            if name.startswith("mysql/") and name.endswith(".json"):
                key = name[len("mysql/"):-len(".json")]
                mysql_data[key] = json.loads(zf.read(name))

        qdrant_data: Dict[str, List[Dict]] = {}
        for name in names:
            if name.startswith("qdrant/") and name.endswith(".json"):
                key = name[len("qdrant/"):-len(".json")]
                qdrant_data[key] = json.loads(zf.read(name))

    feedback_point_lookup = {
        int(r["id"]): r["qdrant_point_id"]
        for r in mysql_data.get("feedback", [])
        if r.get("id") is not None and r.get("qdrant_point_id")
    }

    mysql_result = await _import_mysql(
        db, mysql_data, connection_id_map, target_company, source_company, target_user_id
    )
    qdrant_counts = _import_qdrant(
        qdrant_data,
        connection_id_map,
        source_company,
        target_company,
        mysql_result.get("training_example_id_map", {}),
        feedback_id_map=mysql_result.get("feedback_id_map", {}),
        feedback_point_lookup=feedback_point_lookup,
    )

    all_errors = {
        **{f"mysql.{k}": v for k, v in mysql_result.get("errors", {}).items()},
    }

    return {
        "status": "ok" if not all_errors else "partial",
        "source_company": source_company,
        "target_company": target_company,
        "exported_at": manifest.get("exported_at"),
        "counts": {
            "mysql": mysql_result["inserted"],
            "qdrant": qdrant_counts,
        },
        "errors": all_errors,
    }
