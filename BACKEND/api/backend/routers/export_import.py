"""
Knowledge Export / Import Router
----------------------------------
POST /admin/knowledge/export  — download a ZIP of all learning data
POST /admin/knowledge/import  — upload a ZIP to restore learning into this env
"""

import json
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import get_db
from core.dependencies import get_current_user
from models import User
from services.export_import_service import export_knowledge, import_knowledge

router = APIRouter(prefix="/admin/knowledge", tags=["Knowledge Export/Import"])


# ─────────────────────────────────────────────────────────────────────────────
# Request / response schemas
# ─────────────────────────────────────────────────────────────────────────────

class ExportRequest(BaseModel):
    connection_ids: Optional[List[int]] = None


class ImportSummary(BaseModel):
    status: str
    source_company: str
    target_company: str
    exported_at: Optional[str]
    counts: Dict
    errors: Dict = {}


# ─────────────────────────────────────────────────────────────────────────────
# Endpoints
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/export")
async def export_knowledge_endpoint(
    request: ExportRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Export all learning data for the current user's company as a ZIP file.

    Optionally filter by `connection_ids` to export only specific DB connections.
    If omitted, all connections for the company are exported.

    The returned ZIP can be imported into another environment via POST /admin/knowledge/import.
    """
    if not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required")

    company_code = current_user.company_id
    if not company_code:
        raise HTTPException(status_code=400, detail="User has no company assigned")

    zip_bytes = await export_knowledge(
        db=db,
        company_code=company_code,
        connection_ids=request.connection_ids,
    )

    filename = f"knowledge_export_{company_code}.zip"
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/import", response_model=ImportSummary)
async def import_knowledge_endpoint(
    file: UploadFile = File(..., description="ZIP file produced by /admin/knowledge/export"),
    connection_id_map: str = Form(
        default="{}",
        description=(
            'JSON object mapping source connection IDs to target connection IDs. '
            'Example: {"12": 3, "15": 7}  — source conn 12 → target conn 3, etc.'
        ),
    ),
    target_company_code: Optional[str] = Form(
        default=None,
        description=(
            "Override company code for the target environment "
            "(leave blank to default to the importing admin's own company)"
        ),
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Import a knowledge ZIP into this environment.

    - Upload the ZIP exported from the source environment.
    - Provide `connection_id_map` as a JSON string mapping old → new connection IDs.
    - `target_company_code` defaults to the importing admin's own company if omitted,
      so a cross-company import always lands under the correct tenant even when the
      caller doesn't pass an explicit override.

    All records are upserted — running import twice is safe.
    """
    if not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required")

    if not file.filename or not file.filename.endswith(".zip"):
        raise HTTPException(status_code=400, detail="Uploaded file must be a .zip")

    try:
        raw_map: Dict = json.loads(connection_id_map)
        conn_map: Dict[int, int] = {int(k): int(v) for k, v in raw_map.items()}
    except (json.JSONDecodeError, ValueError):
        raise HTTPException(
            status_code=400,
            detail='connection_id_map must be valid JSON, e.g. {"12": 3, "15": 7}',
        )

    zip_bytes = await file.read()
    if not zip_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")

    resolved_target_company_code = target_company_code or current_user.company_id
    if not resolved_target_company_code:
        raise HTTPException(
            status_code=400,
            detail="User has no company assigned; target_company_code must be provided explicitly",
        )

    result = await import_knowledge(
        db=db,
        zip_bytes=zip_bytes,
        connection_id_map=conn_map,
        target_company_code=resolved_target_company_code,
        target_user_id=current_user.id,
    )

    return result
