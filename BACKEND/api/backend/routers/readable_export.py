"""
Human-readable knowledge export.

The export is precomputed: each uploaded document is summarized in plain
English by a background worker the moment it is uploaded, and those
summaries are aggregated into a single per-company markdown document. This
endpoint just streams that precomputed markdown back to the caller — no
extraction, no LLM call, no zipping happens at request time.

Endpoints
  POST /admin/knowledge/export-readable
       Download the company-level readable summary as `.md`.
  GET  /admin/knowledge/export-readable/status
       JSON with the per-document summary status (UI uses this to know
       whether to show "summary still being prepared").
  POST /admin/knowledge/export-readable/rebuild
       Force-regenerate the aggregate from existing per-document summaries.
       Useful after a manual edit or to recover from a stale state.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import get_db
from core.dependencies import get_current_user
from models import CompanyConfigDocument, User
from services.document_summary_service import (
    SUMMARY_STATUS_NONE,
    SUMMARY_STATUS_PENDING,
    SUMMARY_STATUS_READY,
    get_company_readable_summary,
    rebuild_company_readable_summary,
)
from services.job_dispatcher import dispatch_document_summary

# Byte-order mark prefix. Markdown parsers ignore it, but it forces editors
# (and Postman's "Save Response" feature) to detect UTF-8 instead of falling
# back to the system locale -- which is what corrupts characters like the
# em-dash when admins open the saved file.
_UTF8_BOM = "﻿"

router = APIRouter(
    prefix="/admin/knowledge",
    tags=["Knowledge Export (human-readable)"],
)


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _require_admin(user: User) -> None:
    if not user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required")


def _resolve_company_code(user: User) -> str:
    company_code = user.company_id
    if not company_code:
        raise HTTPException(status_code=400, detail="User has no company assigned")
    return company_code


def _safe_company_slug(company_code: str) -> str:
    slug = "".join(
        ch if ch.isalnum() or ch in {"-", "_"} else "_"
        for ch in (company_code or "company")
    ).strip("_")
    return slug or "company"


def _markdown_response(markdown: str, filename: str) -> Response:
    body = markdown if markdown.startswith(_UTF8_BOM) else _UTF8_BOM + markdown
    return Response(
        content=body,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


# ─────────────────────────────────────────────────────────────────────────────
# Endpoints
# ─────────────────────────────────────────────────────────────────────────────

async def _enqueue_missing_summaries(
    db: AsyncSession,
    company_code: str,
) -> int:
    """Kick off summary jobs for any docs that were uploaded before this
    feature shipped (or somehow ended up without a summary). Returns the
    number of jobs dispatched."""
    docs_result = await db.execute(
        select(CompanyConfigDocument).where(
            CompanyConfigDocument.company_code == company_code
        )
    )
    documents = list(docs_result.scalars().all())

    enqueued = 0
    for doc in documents:
        has_summary = bool((doc.readable_summary or "").strip())
        status = (doc.readable_summary_status or "").lower()
        already_running = status == SUMMARY_STATUS_PENDING
        # Skip docs that already have a ready summary or one in flight.
        if has_summary or status == SUMMARY_STATUS_READY or already_running:
            continue
        # Mark pending right away so the status endpoint reflects reality
        # even before the worker picks the job up. This also stops a second
        # caller from dispatching the same doc again.
        doc.readable_summary_status = SUMMARY_STATUS_PENDING
        doc.readable_summary_error = None
        await dispatch_document_summary(doc.id)
        enqueued += 1

    if enqueued:
        await db.commit()
    return enqueued


@router.post("/export-readable")
async def export_readable_endpoint(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Download the precomputed company-level readable summary as `.md`.

    If any documents are missing a summary (e.g. uploaded before the
    feature shipped), this endpoint also enqueues backfill jobs so the next
    export will include them. The current request still returns immediately
    with whatever is already aggregated."""
    _require_admin(current_user)
    company_code = _resolve_company_code(current_user)

    enqueued = await _enqueue_missing_summaries(db, company_code)

    markdown = await get_company_readable_summary(db, company_code)
    if not markdown:
        # First-time export with no summary yet -- give callers a usable
        # placeholder rather than a 404.
        if enqueued:
            note = (
                f"_We are preparing summaries for {enqueued} uploaded "
                "document(s). Please try this export again in a minute._\n"
            )
        else:
            note = (
                "_No documents have been uploaded yet, or summaries are "
                "still being prepared. Please try again shortly._\n"
            )
        markdown = f"# {company_code}\n## Knowledge Summary\n\n{note}"

    filename = f"knowledge_summary_{_safe_company_slug(company_code)}.md"
    return _markdown_response(markdown, filename)


@router.get("/export-readable/status")
async def export_readable_status_endpoint(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Return per-document summary status. Useful for the UI to show whether
    a freshly uploaded file's summary is still being generated."""
    _require_admin(current_user)
    company_code = _resolve_company_code(current_user)

    docs_result = await db.execute(
        select(CompanyConfigDocument)
        .where(CompanyConfigDocument.company_code == company_code)
        .order_by(
            CompanyConfigDocument.created_at.asc(),
            CompanyConfigDocument.id.asc(),
        )
    )
    documents: List[CompanyConfigDocument] = list(docs_result.scalars().all())

    pending = sum(
        1 for d in documents
        if (d.readable_summary_status or "") == SUMMARY_STATUS_PENDING
    )
    return {
        "company_code": company_code,
        "documents": [
            {
                "id": d.id,
                "file_name": d.file_name,
                "summary_status": d.readable_summary_status or "none",
                "summary_error": d.readable_summary_error,
                "summary_updated_at": _iso(d.readable_summary_updated_at),
            }
            for d in documents
        ],
        "pending_count": pending,
        "ready_count": sum(
            1 for d in documents
            if (d.readable_summary or "").strip()
        ),
        "total_count": len(documents),
    }


@router.post("/export-readable/rebuild")
async def export_readable_rebuild_endpoint(
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Backfill any documents missing a summary, then regenerate the
    company-level aggregate from whatever per-document summaries are on
    file. Runs synchronously so the caller can immediately re-fetch the
    export. Per-document summary jobs run in the background -- the
    aggregate this endpoint returns only includes summaries that finished
    before it ran."""
    _require_admin(current_user)
    company_code = _resolve_company_code(current_user)

    enqueued = await _enqueue_missing_summaries(db, company_code)
    await rebuild_company_readable_summary(db, company_code)
    await db.commit()
    return {
        "status": "rebuilt",
        "company_code": company_code,
        "summaries_enqueued": enqueued,
    }
