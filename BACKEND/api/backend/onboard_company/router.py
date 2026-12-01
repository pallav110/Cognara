"""Admin onboarding API — discover website pages, ingest them + uploaded docs into
company_info_{company_code}, poll ingestion status, and manage ingested sources.

Auth mirrors routers/kb_creator.py (JWT via get_current_user); all endpoints additionally
require admin privileges since this seeds company-wide knowledge, not per-user data.
"""
import logging
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import get_db
from core.dependencies import require_admin
from models import OrganizationOnboardingProfile, User
from onboard_company import service
from onboard_company.schemas import (
    DeleteSourceRequest,
    DiscoverRequest,
    DiscoverResponse,
    ProcessResponse,
    SourceListItem,
    SourceListResponse,
    StatusResponse,
    UpdateOnboardingStatusRequest,
)
from onboard_company.storage.company_info_store import delete_by_source, list_sources

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/admin/onboarding", tags=["Admin Onboarding"])


@router.post("/discover", response_model=DiscoverResponse)
async def discover_pages(
    payload: DiscoverRequest,
    current_user: User = Depends(require_admin),
):
    result = await service.discover(payload.url)
    return DiscoverResponse(**result)


@router.post("/process", response_model=ProcessResponse)
async def process_onboarding(
    url: Optional[str] = Form(None),
    selected_urls: Optional[str] = Form(None, description="Comma-separated list of approved URLs"),
    connection_id: Optional[int] = Form(None),
    files: List[UploadFile] = File(default=[]),
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    urls: List[str] = []
    if selected_urls:
        urls = [u.strip() for u in selected_urls.split(",") if u.strip()]
    elif url:
        urls = [url]

    if not urls and not files:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide at least one URL or file to onboard.",
        )

    company_code = current_user.company_id
    result = await service.enqueue_ingestion(db, company_code, connection_id, urls, files)
    return ProcessResponse(**result)


@router.get("/status/{task_id}", response_model=StatusResponse)
async def get_onboarding_status(
    task_id: str,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    result = await service.get_status(db, task_id)
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Onboarding job not found")
    return StatusResponse(**result)


@router.get("/sources", response_model=SourceListResponse)
async def get_onboarding_sources(
    current_user: User = Depends(require_admin),
):
    company_code = current_user.company_id
    sources = list_sources(company_code)
    return SourceListResponse(sources=[SourceListItem(**s) for s in sources])


@router.delete("/source")
async def delete_onboarding_source(
    payload: DeleteSourceRequest,
    current_user: User = Depends(require_admin),
):
    company_code = current_user.company_id
    delete_by_source(company_code, payload.source)
    return {"status": "deleted", "source": payload.source}


@router.put("/status", response_model=dict)
async def update_onboarding_status(
    payload: UpdateOnboardingStatusRequest,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Update has_onboarded status for the company."""
    company_code = current_user.company_id
    if not company_code:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="User is not linked to a company",
        )

    profile = (
        await db.execute(
            select(OrganizationOnboardingProfile).where(
                OrganizationOnboardingProfile.company_code == company_code
            )
        )
    ).scalar_one_or_none()

    has_onboarded_val = 1 if payload.has_onboarded else 0

    if profile:
        profile.has_onboarded = has_onboarded_val
    else:
        profile = OrganizationOnboardingProfile(
            company_code=company_code,
            has_onboarded=has_onboarded_val,
            onboarding_status="completed",
            subscription_tier_key="starter",
        )
        db.add(profile)

    await db.commit()
    return {"status": "success", "has_onboarded": payload.has_onboarded}

