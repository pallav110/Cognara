"""Orchestration facade for the admin onboarding API (design §5.1).

Keeps router.py thin: discovery is a direct passthrough to web_discovery, while
enqueue_ingestion()/get_status() own the CompanyOnboardingJob tracking row and
background job dispatch so the router never touches models/S3 directly.
"""
import logging
import uuid
from typing import Any, Dict, List, Optional

from fastapi import UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models import CompanyOnboardingJob
from onboard_company.constants import JobStatus
from onboard_company.extraction import web_discovery
from services.s3_storage import upload_company_document_to_s3_with_key

logger = logging.getLogger(__name__)


async def discover(url: str) -> Dict[str, List[str]]:
    """Synchronous-from-the-caller's-perspective discovery of candidate pages."""
    return await web_discovery.discover_links(url)


async def enqueue_ingestion(
    db: AsyncSession,
    company_code: str,
    connection_id: Optional[int],
    urls: List[str],
    files: List[UploadFile],
) -> Dict[str, str]:
    """Stage uploaded files to S3, persist a tracking row, and dispatch the background job.

    Returns {"task_id": ..., "status": "processing"}.
    """
    source_files: List[Dict[str, str]] = []
    for upload in files:
        _url, key = await upload_company_document_to_s3_with_key(company_code, "onboarding", upload)
        source_files.append({"filename": upload.filename or "document", "s3_key": key})

    job_id = str(uuid.uuid4())
    job = CompanyOnboardingJob(
        id=job_id,
        company_code=company_code,
        connection_id=connection_id,
        status=JobStatus.PROCESSING.value,
        percent=0,
        step="queued",
        source_urls=urls,
        source_files=source_files,
    )
    db.add(job)
    await db.commit()

    from services.job_dispatcher import dispatch_company_onboarding

    await dispatch_company_onboarding(job_id, company_code, urls, source_files)

    return {"task_id": job_id, "status": JobStatus.PROCESSING.value}


async def get_status(db: AsyncSession, task_id: str) -> Optional[Dict[str, Any]]:
    """Read the tracking row for a given task_id. Returns None if not found."""
    result = await db.execute(
        select(CompanyOnboardingJob).where(CompanyOnboardingJob.id == task_id)
    )
    job = result.scalar_one_or_none()
    if job is None:
        return None

    return {
        "status": job.status,
        "percent": job.percent,
        "step": job.step,
        "company_profile": job.company_profile,
        "glossary_preview": job.glossary_preview,
        "error": job.error,
    }
